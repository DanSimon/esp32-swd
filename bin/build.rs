//! Build script for the flashable binary: puts linkall.x last among the linker scripts and
//! turns off ld's RWX-segment warning, which esp-hal's linker script always triggers.

fn main() {
    // linkall.x must be the last linker script, or flip-link may misbehave.
    println!("cargo:rustc-link-arg=-Tlinkall.x");

    // esp-hal 1.0's esp32s3.x starts the flash-mapped code region with `.rotext_dummy`, a
    // NOLOAD section with flags WA that only reserves address space so `.text` doesn't
    // overlap `.rodata`. ld merges it into the `.text` segment, which then reads as RWX,
    // though the reservation holds no data and `.text` runs from flash. Turning off only this warning keeps every other
    // linker message visible (CI treats them as errors).
    println!("cargo:rustc-link-arg-bins=-Wl,--no-warn-rwx-segments");
}
