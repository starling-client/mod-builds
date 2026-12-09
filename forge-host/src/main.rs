use axum::{extract::State,http::{HeaderMap,StatusCode},routing::{get,post},Json,Router};
use serde_json::{json,Value};
use std::{env,io::Write,path::PathBuf,process::{Child,Command,Stdio},sync::{Arc,Mutex}};
use subtle::ConstantTimeEq;

struct Host {
    child: Option<Child>,
    stopping: bool,
    token: String,
    dir: PathBuf,
    jar: PathBuf,
    java: String,
    heap: u32,
}
type Shared=Arc<Mutex<Host>>;
type Reply=(StatusCode,Json<Value>);
fn reply(status:StatusCode,data:Value)->Reply{(status,Json(data))}
fn authorized(h:&Host,headers:&HeaderMap)->bool {
    let Some(value)=headers.get("authorization").and_then(|x|x.to_str().ok()).and_then(|x|x.strip_prefix("Bearer ")) else {return false;};
    bool::from(value.as_bytes().ct_eq(h.token.as_bytes()))
}
fn refresh(h:&mut Host)->std::io::Result<()> {
    if let Some(child)=h.child.as_mut() {
        if child.try_wait()?.is_some(){h.child=None;h.stopping=false;}
    }
    Ok(())
}
fn state(h:&Host)->Value {
    json!({"state":if h.stopping {"stopping"} else if h.child.is_some() {"process_running"} else {"offline"},"heap_mib":h.heap,"minecraft_ready":null})
}
fn check(h:&mut Host,headers:&HeaderMap)->Result<(),Reply>{
    if !authorized(h,headers){return Err(reply(StatusCode::UNAUTHORIZED,json!({"error":"unauthorized"})));}
    refresh(h).map_err(|_|reply(StatusCode::INTERNAL_SERVER_ERROR,json!({"error":"process_check_failed"})))
}
async fn status(State(s):State<Shared>,headers:HeaderMap)->Reply{
    let mut h=s.lock().unwrap();
    if let Err(r)=check(&mut h,&headers){return r;}
    reply(StatusCode::OK,state(&h))
}
async fn start(State(s):State<Shared>,headers:HeaderMap)->Reply{
    let mut h=s.lock().unwrap();
    if let Err(r)=check(&mut h,&headers){return r;}
    if h.child.is_some(){return reply(StatusCode::CONFLICT,state(&h));}
    if !h.jar.is_file(){return reply(StatusCode::SERVICE_UNAVAILABLE,json!({"error":"forge_jar_missing"}));}
    // Fixed, administrator-configured arguments only. No remote shell or uploaded executable.
    let child=Command::new(&h.java).current_dir(&h.dir)
        .arg("-Xms512M").arg(format!("-Xmx{}M",h.heap)).arg("-jar").arg(&h.jar).arg("nogui")
        .stdin(Stdio::piped()).stdout(Stdio::inherit()).stderr(Stdio::inherit()).spawn();
    match child {Ok(c)=>{h.child=Some(c);reply(StatusCode::ACCEPTED,state(&h))},
        Err(_)=>reply(StatusCode::SERVICE_UNAVAILABLE,json!({"error":"start_failed"}))}
}
async fn stop(State(s):State<Shared>,headers:HeaderMap)->Reply{
    let mut h=s.lock().unwrap();
    if let Err(r)=check(&mut h,&headers){return r;}
    if h.stopping || h.child.is_none(){return reply(StatusCode::OK,state(&h));}
    let result=h.child.as_mut().and_then(|c|c.stdin.as_mut()).map(|stdin|stdin.write_all(b"stop\n").and_then(|_|stdin.flush()));
    if matches!(result,Some(Ok(()))){h.stopping=true;reply(StatusCode::ACCEPTED,state(&h))}
    else {reply(StatusCode::SERVICE_UNAVAILABLE,json!({"error":"stop_signal_failed"}))}
}
#[tokio::main]
async fn main(){
    let token=env::var("FORGE_HOST_TOKEN").expect("configure FORGE_HOST_TOKEN");
    assert!(token.len()>=32,"use a random token of at least 32 characters");
    let dir=PathBuf::from(env::var("FORGE_DIR").expect("configure FORGE_DIR")).canonicalize().expect("Forge directory");
    let jar=dir.join(env::var("FORGE_JAR").expect("configure FORGE_JAR")).canonicalize().expect("Forge JAR");
    assert!(jar.starts_with(&dir),"Forge JAR must be inside FORGE_DIR");
    let heap=env::var("FORGE_HEAP_MIB").unwrap_or_else(|_|"3072".into()).parse::<u32>().expect("heap MiB");
    assert!((1024..=16384).contains(&heap),"heap must be 1024–16384 MiB");
    let state=Arc::new(Mutex::new(Host{child:None,stopping:false,token,dir,jar,java:env::var("FORGE_JAVA").unwrap_or_else(|_|"java".into()),heap}));
    let app=Router::new().route("/v1/host/status",get(status)).route("/v1/host/start",post(start)).route("/v1/host/stop",post(stop)).with_state(state);
    let listener=tokio::net::TcpListener::bind("127.0.0.1:8788").await.expect("bind loopback");
    axum::serve(listener,app).await.expect("serve");
}
