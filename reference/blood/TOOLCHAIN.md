# Blood Toolchain & Verification Status (`reference/blood/`)

This document tracks toolchain pinning, CI policy, and local verification status for the Blood reference implementation of the Spatial Mesh Arbiter (`https://github.com/anomalyco/blood`, `https://blood-lang.org/`).

> **Note:** Target compiler is **Anomaly's Blood** (`anomalyco/blood`, `blood-lang.org`), not the unrelated `jkindrix/blood` project.

---

## 1. Current Verification Status

- **Installed locally:** **No.** The `blood` CLI is not installed in this environment.
- **Last `blood check` / `blood test` run:** **Not executed (unverified toolchain).**
- **Syntax baseline:** Written against the documented `anomalyco/blood` `v0.0.28` (Dec 30, 2026) syntax (`namespace`, dot paths, `pub`/`priv`, `@derive(Copy, Eq)`, mutable-by-default `let`, no `let mut`, no `import`, no `as`, no trailing `;`, `needs` omitted for zero-effect purity, explicit `to_*()` conversions, `loop (...) { ... continue(...) }`, `test "..." { ... }`).
- **Task card status:** Task cards under `reference/blood/tasks/` (including `CORE-01-fixed-math-and-dilation.md`) remain **open** and MUST NOT be deleted until `blood check` and `blood test` pass against a pinned local compiler.
- **Spec-level check:** Run `python3 tools/spec-check/check.py` to validate repository invariants and schemas independently of the Blood toolchain.

---

## 2. Pre-Alpha Pinning Instructions

Blood is early pre-alpha with breaking releases and no backward-compatibility guarantee before `1.0`. Once installed locally, **pin the exact release version and git commit hash** below instead of floating on unpinned builds:

```yaml
compiler: blood
repo: https://github.com/anomalyco/blood
version: "<UNPINNED — fill exact `blood --version` output, e.g. 0.0.28>"
commit: "<UNPINNED — fill exact upstream release commit SHA>"
platform: "<e.g. macos-arm64 | linux-x86_64 | linux-arm64>"
installed_at: "<ISO-8601 date>"
```

### Supported Platforms (`v0.0.28`)

- macOS 15+ Apple Silicon (`macos-arm64`, Xcode Command Line Tools required)
- Linux `x86-64` (`linux-x86_64`, glibc 2.27+, Clang 16+, Haswell/Zen or newer; set `BLOOD_CPU=generic` for older CPUs)
- Linux `arm64` (`linux-arm64`, glibc 2.27+, Clang 16+)
- Windows 10/11 `x86-64` (experimental)

### Manual Installation (Pinned Release Archive)

Inspect installer scripts before running them, or download and SHA-256-verify a pinned release tarball from `https://github.com/anomalyco/blood/releases`:

```sh
ver=0.0.28
host=macos-arm64 # or linux-x86_64 | linux-arm64
base="https://github.com/anomalyco/blood/releases/download/v$ver"
archive="blood-$ver-$host.tar.gz"

tmp=$(mktemp -d)
curl -fsSL "$base/$archive" -o "$tmp/$archive"
curl -fsSL "$base/SHA256SUMS.txt" -o "$tmp/SHA256SUMS.txt"
(cd "$tmp" && grep " $archive\$" SHA256SUMS.txt > archive.sha256 && shasum -a 256 -c archive.sha256)
mkdir -p "$HOME/.local/blood"
tar -xzf "$tmp/$archive" -C "$HOME/.local/blood"
export PATH="$HOME/.local/blood:$PATH"
blood --version
```

Record the output of `blood --version` and the matching upstream commit hash in the pinning block above.

---

## 3. Non-Blocking CI Policy

Per `reference/blood/PROFILE.md` §1:

- Blood CI checks are **informational / non-blocking** while Blood remains pre-alpha.
- Blood compiler bugs, syntax churn, or missing stdlib primitives MUST NEVER cause normative `spec/` documents, `spec/schemas/**/*.yaml`, or `conformance/vectors/**` to be weakened.
- If a compiler or stdlib issue blocks compilation after installation, stop and report a `GAP(...)` or toolchain blocker with the exact `blood --version` and diagnostic output.

---

## 4. How to Run Verification Once Installed

From the repository root (`/Users/achoi/Documents/ayc/spatial-mesh-arbiter`), once `blood` is installed and pinned:

```sh
# 1. Confirm pinned version
blood --version

# 2. Type- and effect-check the core-math slice (expects zero IO/Clock/Random/Net effects)
blood check reference/blood/src/core/int128.blood \
            reference/blood/src/core/fixed_math.blood \
            reference/blood/src/core/dilation.blood \
            reference/blood/tests/core_math_test.blood

# 3. Run the core-math conformance vector tests
blood test reference/blood/tests/core_math_test.blood

# 4. Run repository spec linter
python3 tools/spec-check/check.py
```

Note that `reference/blood/` does not yet include a `package.blood` manifest; when bootstrapping package execution with `blood`, bind the files into a package whose root includes `src/core/` and `tests/` (or run with the package manifest added in a follow-up task). If any `v0.0.28+` syntax mismatch appears on the first real compiler run (for example tuple destructuring syntax, `std.i64.MIN` / `std.i32.MIN` constant paths, or exact `str.byte` signatures), fix the `.blood` source without altering any expected vector values and re-run `blood test` + `python3 tools/spec-check/check.py`.

---

## 5. Slice Ownership (`core-math`)

Files in Phase 4A (`core-math` slice):

- `reference/blood/TOOLCHAIN.md` (this file)
- `reference/blood/src/core/int128.blood`
- `reference/blood/src/core/fixed_math.blood`
- `reference/blood/src/core/dilation.blood`
- `reference/blood/tests/core_math_test.blood`

Every function in `src/core/` omits `needs` (empty effect set: zero `IO`, `Net`, `Fs`, `Clock`, or `Random`), uses zero floating-point types (`DET-01`), and guards overflow/shift bounds before arithmetic executes so saturation never relies on Blood overflow traps or `requires`/`ensures` runtime traps (`ADR-0001`).
