#![no_std]
#![no_main]

use core::panic::PanicInfo;
use core::ptr::{read_volatile, write_volatile};

use cortex_m_rt::entry;
use rtt_target::{rprintln, rtt_init_print};

const LED: u32 = 15;
const HALF_PERIOD_CYCLES: u32 = 9_000_000;

/// FICR.INFO.VARIANT: the build code's letter is bits 15:8.
const FICR_INFO_VARIANT: usize = 0x1000_0104;
const APPROTECT_MIN_BUILD_CODE: u8 = b'F';

/// UICR.APPROTECT, and the value that leaves the debug port to firmware.
const UICR_APPROTECT: usize = 0x1000_1208;
/// APPROTECT.DISABLE, and the value that opens the debug port until the next reset.
const APPROTECT_DISABLE: usize = 0x4000_0558;
const APPROTECT_DISABLED: u32 = 0x5A;

/// UICR.REGOUT0: bits 2:0 set REG0's output, the GPIO supply when the board powers VDDH.
/// Erased, it selects 1.8 V.
const UICR_REGOUT0: usize = 0x1000_1304;
const REGOUT0_VOUT_MASK: u32 = 0b111;
const REGOUT0_VOUT_3V3: u32 = 5;

/// NVMC: CONFIG enables writes to flash and UICR, READY shows a write has finished.
const NVMC_READY: usize = 0x4001_E400;
const NVMC_CONFIG: usize = 0x4001_E504;
const NVMC_CONFIG_WEN: u32 = 1;

/// Port 0's GPIO registers.
const P0_OUTSET: usize = 0x5000_0508;
const P0_OUTCLR: usize = 0x5000_050C;
const P0_DIRSET: usize = 0x5000_0518;

unsafe fn uicr_write(address: usize, value: u32, mask: u32) -> bool {
    let address = address as *mut u32;
    unsafe {
        let current = read_volatile(address);
        if current & mask == value & mask || current & value & mask != value & mask {
            return false;
        }
        write_volatile(NVMC_CONFIG as *mut u32, NVMC_CONFIG_WEN);
        while read_volatile(NVMC_READY as *const u32) == 0 {}
        write_volatile(address, value | !mask);
        cortex_m::asm::dsb();
        while read_volatile(NVMC_READY as *const u32) == 0 {}
        write_volatile(NVMC_CONFIG as *mut u32, 0);
        while read_volatile(NVMC_READY as *const u32) == 0 {}
    }
    true
}

#[entry]
fn main() -> ! {
    unsafe {
        let mut written = false;
        let build_code = (read_volatile(FICR_INFO_VARIANT as *const u32) >> 8) as u8;
        if build_code >= APPROTECT_MIN_BUILD_CODE {
            written |= uicr_write(UICR_APPROTECT, APPROTECT_DISABLED, u32::MAX);
            write_volatile(APPROTECT_DISABLE as *mut u32, APPROTECT_DISABLED);
        }
        written |= uicr_write(UICR_REGOUT0, REGOUT0_VOUT_3V3, REGOUT0_VOUT_MASK);
        if written {
            cortex_m::peripheral::SCB::sys_reset();
        }
        write_volatile(P0_DIRSET as *mut u32, 1 << LED);
    }
    rtt_init_print!();
    rprintln!("nRF52840 blinky");
    let mut on = false;
    loop {
        on = !on;
        let register = if on { P0_OUTSET } else { P0_OUTCLR };
        rprintln!("led {}", if on { "on" } else { "off" });
        unsafe { write_volatile(register as *mut u32, 1 << LED) };
        cortex_m::asm::delay(HALF_PERIOD_CYCLES);
    }
}

#[panic_handler]
fn panic(info: &PanicInfo) -> ! {
    rprintln!("{}", info);
    loop {}
}
