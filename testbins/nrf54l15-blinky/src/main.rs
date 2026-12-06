#![no_std]
#![no_main]

use core::panic::PanicInfo;
use core::ptr::write_volatile;

use cortex_m_rt::entry;
use rtt_target::{rprintln, rtt_init_print};

const LED: u32 = 9;
const HALF_PERIOD_CYCLES: u32 = 3_500_000;

/// TAMPC's PROTECT.DOMAIN[0] signal controls, at their secure addresses.
const TAMPC_DOMAIN0: usize = 0x500D_C000 + 0x500;
const DBGEN_CTRL: usize = TAMPC_DOMAIN0;
const NIDEN_CTRL: usize = TAMPC_DOMAIN0 + 0x08;
const SPIDEN_CTRL: usize = TAMPC_DOMAIN0 + 0x10;
const SPNIDEN_CTRL: usize = TAMPC_DOMAIN0 + 0x18;
/// Every write to a CTRL register carries this key in its top half.
const TAMPC_KEY: u32 = 0x50FA << 16;
/// CTRL's WRITEPROTECTION field (bits 7:4) set to Clear, which unlocks VALUE.
const TAMPC_CLEAR_WRITE_PROTECTION: u32 = 0xF << 4;
/// CTRL's VALUE bit: the signal is high.
const TAMPC_VALUE_HIGH: u32 = 1;

/// Port 2's GPIO registers, at their secure addresses.
const P2: usize = 0x5005_0400;
const P2_OUTSET: usize = P2 + 0x004;
const P2_OUTCLR: usize = P2 + 0x008;
const P2_DIRSET: usize = P2 + 0x014;

#[entry]
fn main() -> ! {
    unsafe {
        for ctrl in [DBGEN_CTRL, NIDEN_CTRL, SPIDEN_CTRL, SPNIDEN_CTRL] {
            write_volatile(ctrl as *mut u32, TAMPC_KEY | TAMPC_CLEAR_WRITE_PROTECTION);
            write_volatile(ctrl as *mut u32, TAMPC_KEY | TAMPC_VALUE_HIGH);
        }
        write_volatile(P2_DIRSET as *mut u32, 1 << LED);
    }
    rtt_init_print!();
    rprintln!("nRF54L15 blinky");
    let mut on = false;
    loop {
        on = !on;
        let register = if on { P2_OUTSET } else { P2_OUTCLR };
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
