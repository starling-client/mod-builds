#!/usr/bin/env bash
# A fix to a game build's own tools made after it shipped (hotfix/<build>/, which mirrors the game's checkout),
# laid over the checkout its base keeps (~/store/source) before its mods build. Only tools that plan a mod's build
# go here, never the game's crates: a mod still has to link against the libraries the APK ships.
#
#   hotfix/7a34d592d5da.../tools/android_native_sdk.py: Preview 8 gave the patch tool the APK's features without the
#   ones they turn on (client, friends), so every client mixin failed (Starling 3686f8853b3, 2026-12-07).
#   hotfix/4dd63858a1eb.../ and hotfix/8eb271b31629.../tools/android_native_sdk.py: 0.9.2's and 0.9.1's tool gave a mod
#   with its own bridge to the old API (Sunrise Tweaks 0.2.0's compat.rs) starling_compat's traits of the same
#   methods, and every call was ambiguous (Starling 8c9a5f38c58, 2026-12-10).
#   hotfix/e8f7d1528fd3.../tools/android_native_sdk.py: 0.9.3's and 0.9.4's tool took the game's own game_tests for a
#   test module and left it out, so every mixin in sunrise-gameplay's server code failed (Starling a627faea84a).
#   It also left out a crate the client only renames (`pub use sunrise_theme as theme;`), so every mixin in
#   sunrise-client-gameplay failed (Starling f1a187f0847).
set -euo pipefail

fix="$(dirname "$0")/../hotfix/${BUILD:?}"
[ -d "$fix" ] || exit 0
cp -rv "$fix/." "$HOME/store/source/"
