//! Cargo build script for the flashable binary: puts linkall.x last among the linker scripts,
//! and turns off ld's RWX-segment warning, which esp-hal's linker script always triggers.

fn main() {
    // linkall.x must be the last linker script (otherwise it might cause problems with flip-link)
    println!("cargo:rustc-link-arg=-Tlinkall.x");

    // esp-hal 1.0's esp32s3.x starts the flash-mapped code region with `.rotext_dummy`, a
    // NOLOAD section that only reserves address space so `.text` doesn't overlap `.rodata`
    // (both regions map the same flash). Its output flags are WA, and ld merges it into the
    // `.text` segment, which then reads as RWX ("has a LOAD segment with RWX permissions"). No
    // byte of that segment is ever written: the reservation holds no data, and `.text` runs
    // from flash. So this is a property of the HAL's layout, not of this firmware; turning off
    // that one ld warning keeps every other linker message visible (CI treats them as errors).
    println!("cargo:rustc-link-arg-bins=-Wl,--no-warn-rwx-segments");
}
