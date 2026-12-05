//! Blinks a Pico's LED by poking the RP2040's registers directly: no HAL and no clock
//! setup, so the core runs on the ring oscillator the boot ROM leaves it on (a few MHz).
#![no_std]
#![no_main]

use core::panic::PanicInfo;
use core::ptr::write_volatile;

use cortex_m_rt::entry;

/// The LED's GPIO: 25 on a Pico. Clones vary.
const LED: u32 = 25;
/// `asm::delay` cycles per half period: about half a second on the ring oscillator, by
/// timing the LED on a board (the oscillator's speed varies from chip to chip).
const HALF_PERIOD_CYCLES: u32 = 750_000;

/// RESETS: a block's bit set in RESET holds it in reset; RESET_DONE shows it's out.
const RESETS: usize = 0x4000_C000;
const RESET_DONE: usize = RESETS + 0x8;
/// Writes to a peripheral's address plus this clear the bits written (atomic alias).
const CLEAR_ALIAS: usize = 0x3000;
const IO_BANK0_BIT: u32 = 1 << 5;
const PADS_BANK0_BIT: u32 = 1 << 8;

/// GPIOn_CTRL sits at IO_BANK0 + 4 + 8n; function 5 hands the pin to SIO.
const IO_BANK0: usize = 0x4001_4000;
const FUNCSEL_SIO: u32 = 5;

/// SIO's single-cycle GPIO registers.
const SIO_GPIO_OUT_XOR: usize = 0xD000_001C;
const SIO_GPIO_OE_SET: usize = 0xD000_0024;

/// The stage-2 boot block, which the boot ROM checks and runs before jumping here. The
/// generic 03h one works with any QSPI flash, so it suits a clone with an unknown chip.
#[unsafe(link_section = ".boot2")]
#[used]
pub static BOOT2_FIRMWARE: [u8; 256] = rp2040_boot2::BOOT_LOADER_GENERIC_03H;

#[entry]
fn main() -> ! {
    let bits = IO_BANK0_BIT | PADS_BANK0_BIT;
    // SAFETY: fixed RP2040 register addresses, and nothing else runs.
    unsafe {
        write_volatile((RESETS + CLEAR_ALIAS) as *mut u32, bits);
        while core::ptr::read_volatile(RESET_DONE as *const u32) & bits != bits {}
        write_volatile((IO_BANK0 + 4 + 8 * LED as usize) as *mut u32, FUNCSEL_SIO);
        write_volatile(SIO_GPIO_OE_SET as *mut u32, 1 << LED);
    }
    loop {
        // SAFETY: as above.
        unsafe { write_volatile(SIO_GPIO_OUT_XOR as *mut u32, 1 << LED) };
        cortex_m::asm::delay(HALF_PERIOD_CYCLES);
    }
}

#[panic_handler]
fn panic(_: &PanicInfo) -> ! {
    loop {}
}
