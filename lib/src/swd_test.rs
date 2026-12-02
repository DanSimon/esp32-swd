//! Bare SWD comms test (`test-swd` feature): performs the JTAG→SWD switch, reads
//! DPIDR, and powers up the debug domain in a loop, printing results over serial.

use embassy_time::{Duration, Timer};
use esp_println::println;

use crate::dap::swd::{Ack, Request, SwdDriver};

// DP register addresses (2-bit index: addr field = A[3:2] >> 2)
const DP_DPIDR: u8 = 0; // 0x00 read  (ABORT is also addr 0, write)
const DP_CTRLSTAT: u8 = 1; // 0x04

// CTRL/STAT bits
const CTRL_CSYSPWRUPREQ: u32 = 1 << 30;
const CTRL_CDBGPWRUPREQ: u32 = 1 << 28;
const STAT_CSYSPWRUPACK: u32 = 1 << 31;
const STAT_CDBGPWRUPACK: u32 = 1 << 29;

fn dp_read(swd: &mut SwdDriver, addr: u8) -> Result<u32, u8> {
    match swd.read(Request {
        apndp: false,
        rnw: true,
        addr,
    }) {
        Ok((Ack::Ok, v)) => Ok(v),
        Ok((Ack::Wait, _)) => Err(0b010),
        Ok((Ack::Fault, _)) => Err(0b100),
        Err(raw) => Err(raw),
    }
}

fn dp_write(swd: &mut SwdDriver, addr: u8, val: u32) -> Result<(), u8> {
    match swd.write(
        Request {
            apndp: false,
            rnw: false,
            addr,
        },
        val,
    ) {
        Ok(Ack::Ok) => Ok(()),
        Ok(Ack::Wait) => Err(0b010),
        Ok(Ack::Fault) => Err(0b100),
        Err(raw) => Err(raw),
    }
}

fn ack_name(raw: u8) -> &'static str {
    match raw {
        0b001 => "OK",
        0b010 => "WAIT",
        0b100 => "FAULT",
        0b111 => "LINE_HIGH (no response)",
        0b000 => "LINE_LOW",
        0xFF => "PARITY_ERR",
        _ => "unknown",
    }
}

pub async fn swd_test_task(mut swd: SwdDriver) -> ! {
    println!("SWD test starting");

    loop {
        // Step 1: line reset + 0xE79E selector, to put the target into SWD mode.
        swd.jtag_to_swd();

        // Step 2: DPIDR read — baseline to confirm the target is responding
        match dp_read(&mut swd, DP_DPIDR) {
            Ok(v) => println!("DPIDR = 0x{:08X}", v),
            Err(raw) => println!("DPIDR ack=0b{:03b} ({})", raw, ack_name(raw)),
        }

        // Step 3: Power up debug domain
        match dp_write(&mut swd, DP_CTRLSTAT, CTRL_CSYSPWRUPREQ | CTRL_CDBGPWRUPREQ) {
            Ok(()) => println!("CTRL/STAT power-up OK"),
            Err(raw) => println!("CTRL/STAT write ack=0b{:03b} ({})", raw, ack_name(raw)),
        }

        // Step 4: Read back CTRL/STAT
        match dp_read(&mut swd, DP_CTRLSTAT) {
            Ok(v) => println!(
                "CTRL/STAT = 0x{:08X}  SYS_ACK={} DBG_ACK={}",
                v,
                (v & STAT_CSYSPWRUPACK) != 0,
                (v & STAT_CDBGPWRUPACK) != 0,
            ),
            Err(raw) => println!("CTRL/STAT read ack=0b{:03b} ({})", raw, ack_name(raw)),
        }

        Timer::after(Duration::from_secs(2)).await;
    }
}
