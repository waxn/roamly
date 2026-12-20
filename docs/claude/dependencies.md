# Dependencies

_Read when: Changing requirements.txt/constraints.txt, Gradle versions, or upgrading a pinned package._

## Dependencies

**`requirements.txt` is intent; `constraints.txt` is resolution.** The
specifiers in `requirements.txt` say what the app needs (`Django>=6.0,<7.0`);
`constraints.txt` pins exactly what that resolves to, and the `Dockerfile`
installs with `-c constraints.txt`. Before this split existed there was no
lockfile of any kind, so nobody could say what was installed — it was whatever
PyPI's latest was at the last `up -d --build` — two rebuilds of one commit
could differ, and a stack of majors (gunicorn 21→26, Pillow 10→12,
django-redis 5→7, qrcode 7→8, timezonefinder 6→9) sat reachable behind
unbounded `>=` specifiers, able to land silently on any rebuild.

**Adding a package means editing both files.** Upgrading means editing a
version in `constraints.txt`, rebuilding, verifying, committing — which is
also the rollback: `git revert` and rebuild. Only **direct** dependencies are
pinned; transitives float, because pinning a full tree needs a real resolver
(pip-tools/uv) and a partial file claiming completeness is worse than one that
states its scope.

**Three dependencies are deliberately not at their newest published version**,
each of which reads as an oversight unless the reason travels with it:

- **`numpy<2.4.0`** — NumPy 2.4.0 made x86-64-v2 (SSE4.2/POPCNT) a mandatory
  runtime baseline **with no fallback**, so it crashes on VPS/hypervisor
  default vCPU models (QEMU's `qemu64`) even on real x86_64 hardware. The cap
  restores the SSE2-baseline wheel with runtime dispatch. Lifting it breaks
  deployment on exactly the virtualised hardware this self-hosts on. (`scipy`,
  pulled in by `reverse-geocode`, accepts `numpy>=2.0,<2.8`, so the cap costs
  nothing there.)
- **`geoip2fast`** — **upstream is abandoned.** 1.2.2 (June 2024) is the final
  release, and the bundled `geoip2fast-ipv6.dat.gz` country database ages with
  it, so the Monitoring country breakdown will slowly misattribute reallocated
  IP ranges. Not an error — a decay, and a known dead end: replacing it means
  picking a different offline country DB, not upgrading this one.
- **MapLibre GL JS stays on v5** (vendored, 5.24.0 — the *final* 5.x, not a
  stale pin). See the Globe entry under Map tools for why v6 is not a bump.
  **The vendored file carries a local patch**: `DOM.removeAttributes` iterates
  `Array.from(e.attributes)` rather than the live `NamedNodeMap`, backporting
  the fix for GHSA-jrc7-96c5-q579 (the attribution sanitizer skipped the
  attribute after each one it removed, so `<details open ontoggle=…>` survived;
  fixed upstream only in 6.4.1). Replacing the file drops the patch — re-apply it.

**Android:** boarding-pass scanning uses ML Kit's **bundled** `barcode-scanning` (model in the APK, ~2–3 MB), deliberately not `play-services-mlkit-barcode-scanning`, which needs Play Services. `kotlin` is pinned to the 2.3 line by **KSP**, which has no 2.4.x
release and which both Hilt and Room run through. `okhttp` stays on 4.x
because 5.x is only reachable together with Retrofit 3, which changes API
surface exactly where `SessionGuardInterceptor` and the `X-Roamly-Client` auth
interceptor sit. `coil` 2.7.0 is **terminal** for that artifact — Coil 3 moved
to `io.coil-kt.coil3` with a package rename, so "updating" means migrating
every `AsyncImage` call site.

## Native code (Rust): `roadmatch/`

**`roadmatch/` is a PyO3 extension (`roamly_roadmatch`), the Rust port of the
Trip Lines map matcher in `tracker/road_match.py`** (`RoadGraph`, candidate
search, bounded Dijkstra, the HMM `match`). About 13× faster than the Python
on the same input. **The Python stays the reference and the fallback**:
`road_match.match_track` uses the extension when it is importable, else the
Python, and the two must agree exactly (iteration orders, tie-breaks and float
evaluation order are mirrored on purpose; see the header of `src/lib.rs`).
"Fallback" covers run time too: with `native=None`, any exception out of the
extension — a Rust panic is caught at the boundary (`catch_unwind`) and raised
as `RuntimeError`; pyo3's `PanicException`, a `BaseException`, is caught too —
makes that call use the Python matcher, logged once per process.
`native=True` (the parity check) re-raises instead, so a broken extension
fails the build rather than quietly comparing Python with Python.
- **Input guards, shared by both sides.** `match_track` sanitises before either
  matcher runs (`_sanitise_points`, `_sanitise_ways`): fixes whose position
  isn't a real lng/lat (NaN, ±inf, 1e300) are dropped and the result is
  re-indexed to the caller's list (the chain steps over them, like a fix with
  no road near); a non-finite accuracy reads as unknown; a way with an invalid
  vertex is dropped; a segment whose bounding box covers more than
  `MAX_SEGMENT_CELLS` (65,536) index cells is cut out and its way split around
  it; a corridor over `MAX_INDEX_CELLS` (6 M, short segments counted as 4)
  raises `ValueError`. One way from (0, 0) to a real road once asked the index
  for ~170 M cells: gigabytes in Python, and an allocation **abort** in Rust
  that killed the gunicorn worker. `lib.rs` re-checks everything (the caps
  arrive in `_native_params`) and counts the index cells *before* allocating,
  returning `ValueError` instead — an allocation failure can't be caught, only
  prevented. Rust unit tests (`cargo test` in `roadmatch/`) cover NaN/inf/1e300
  input, a single edge, a one-way street and both caps; the parity script runs
  one drive through the guards.

- **Pins:** `pyo3 = "0.30"` with `abi3-py313` (one wheel for CPython ≥ 3.13),
  `Cargo.lock` committed and built with `--locked`; Rust toolchain `1.100.0`
  (installed with rustup in the Dockerfile's `roadmatch` stage, per
  `TARGETARCH`, so amd64 and arm64 both build natively); `maturin==1.16.0`.
  Upgrading any of them is a Dockerfile/Cargo edit plus a rebuild.
- **Built only in the image.** The `roadmatch` stage compiles the wheel; the app
  stage installs it, then runs **`python -m tracker.road_match_parity`**, which
  matches 40 seeded noisy drives (one-way streets, a roundabout, stray and
  ineligible fixes) with both implementations and **fails the build** on any
  difference, so a published image can't draw different lines from the
  reference. CI's test container has no Rust toolchain (and the workflow files
  must not be edited), so the suite runs the Python matcher there;
  `test_road_match.test_native_matcher_agrees_with_python` runs the parity check
  wherever the extension is installed.
- **Changing the matcher means changing both** `road_match.py` and
  `roadmatch/src/lib.rs`, and bumping `road_match.MATCHER_VERSION` (it keys the
  Trip Lines run cache). Constants are passed from Python (`_native_params`),
  so tuning them needs no Rust change.
- **Local build:** `pip install maturin==1.16.0 && cd roadmatch && maturin build
  --release --locked --compatibility linux --auditwheel skip`, then pip-install
  the wheel. `roadmatch/target/` is ignored by git and Docker.
- The release profile targets the generic x86-64 baseline (no
  `target-cpu=native`), for the same reason as the NumPy cap above: the server
  may run on a `qemu64` vCPU.

**`django-cors-headers` was removed** (it was pinned but never in `INSTALLED_APPS` or `MIDDLEWARE`, so it did nothing). The app serves no cross-origin API on purpose: the CSRF-exempt endpoints rely on a non-simple request forcing a preflight that nothing answers (`_require_api_intent`), so adding a CORS middleware back would weaken that, not just restore a package.

**`cloudflared` is copied into the image** from the pinned `cloudflare/cloudflared:<version>` image (Dockerfile, a static Go binary). Only a backup server uses it (`ha-connector` and `tunnel` services, `docs/claude/ha.md`). Bump the tag like any pin; Cloudflare supports releases for a year. **`cryptography`** (AES-GCM, HKDF) encrypts the backup server's node-to-node traffic and pairing bundle (`tracker/ha/crypto.py`).
