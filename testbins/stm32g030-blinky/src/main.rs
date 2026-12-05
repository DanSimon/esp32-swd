#![no_std]
#![no_main]

use core::panic::PanicInfo;
use core::ptr::{read_volatile, write_volatile};

use cortex_m_rt::entry;
use rtt_target::{rprintln, rtt_init_print};

const LED: u32 = 2;
const HALF_PERIOD_CYCLES: u32 = 2_400_000;

/// RCC_IOPENR: bit 3 clocks GPIOD.
const RCC_IOPENR: usize = 0x4002_1034;
const IOPENR_GPIODEN: u32 = 1 << 3;

/// GPIOD's registers: MODER takes two bits a pin (01 is output), ODR the output levels.
const GPIOD: usize = 0x5000_0C00;
const GPIOD_MODER: usize = GPIOD;
const GPIOD_ODR: usize = GPIOD + 0x14;
const MODER_OUTPUT: u32 = 0b01;

#[entry]
fn main() -> ! {
    unsafe {
        let iopenr = read_volatile(RCC_IOPENR as *const u32);
        write_volatile(RCC_IOPENR as *mut u32, iopenr | IOPENR_GPIODEN);
        let moder = read_volatile(GPIOD_MODER as *const u32) & !(0b11 << (2 * LED));
        write_volatile(GPIOD_MODER as *mut u32, moder | MODER_OUTPUT << (2 * LED));
    }
    rtt_init_print!();
    rprintln!("STM32G030 blinky");
    loop {
        let odr = unsafe { read_volatile(GPIOD_ODR as *const u32) } ^ (1 << LED);
        rprintln!("led {}", if odr & (1 << LED) != 0 { "on" } else { "off" });
        unsafe { write_volatile(GPIOD_ODR as *mut u32, odr) };
        cortex_m::asm::delay(HALF_PERIOD_CYCLES);
    }
}

#[panic_handler]
fn panic(info: &PanicInfo) -> ! {
    rprintln!("{}", info);
    loop {}
}
