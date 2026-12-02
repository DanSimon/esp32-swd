//! Build script: sets `cfg(probe)` for a normal probe build, i.e. one without either
//! bring-up test feature (`test-pins`, `test-swd`), which skip the USB probe stack.

fn main() {
    println!("cargo::rustc-check-cfg=cfg(probe)");
    let test = ["CARGO_FEATURE_TEST_PINS", "CARGO_FEATURE_TEST_SWD"]
        .iter()
        .any(|f| std::env::var_os(f).is_some());
    if !test {
        println!("cargo::rustc-cfg=probe");
    }
}
