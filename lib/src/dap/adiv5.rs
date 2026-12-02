//! ADIv5 Debug Port layer: typed DP register access, layered over the raw SWD
//! driver. Reference: ARM IHI0031F.

use super::swd::Ack;
use super::swd::Request;
use super::swd::SwdDriver;

/// Failure modes of a DP access.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    /// WAIT or FAULT ACK from the target.
    Ack(u8),
    /// Bad ACK bit pattern or parity mismatch.
    Protocol,
}

/// DP register byte offsets (`A[3:2]` is encoded as `(offset >> 2) & 0x3`).
pub mod dp {
    /// Read-only identification register.
    pub const DPIDR: u8 = 0x00;
    /// Write-only; shares an address with DPIDR.
    pub const ABORT: u8 = 0x00;
}

/// The ADIv5 view of the target, owning the SWD driver underneath it.
///
/// There is deliberately no AP or memory layer here. A CMSIS-DAP probe is a wire
/// adapter: the host (probe-rs) issues every AP and memory access itself as raw
/// `DAP_Transfer` packets, so the only ADIv5 the firmware performs on its own behalf
/// is the poll task's DPIDR read. It never requests DP power-up: that would change
/// the target's power behavior just because the probe is plugged in.
pub struct Adiv5 {
    pub swd: SwdDriver,
}

impl Adiv5 {
    /// Wrap an SWD driver.
    pub fn new(swd: SwdDriver) -> Self {
        Self { swd }
    }

    /// Write a DP register.
    pub fn dp_write(&mut self, addr: u8, val: u32) -> Result<(), Error> {
        let req = Request {
            apndp: false,
            rnw: false,
            addr: (addr >> 2) & 0x3,
        };
        swd_write_to_result(self.swd.write(req, val))
    }

    /// Read a DP register.
    pub fn dp_read(&mut self, addr: u8) -> Result<u32, Error> {
        let req = Request {
            apndp: false,
            rnw: true,
            addr: (addr >> 2) & 0x3,
        };
        swd_to_result(self.swd.read(req))
    }
}

/// Map a raw SWD read result onto `Error`.
fn swd_to_result(r: Result<(Ack, u32), u8>) -> Result<u32, Error> {
    match r {
        Ok((Ack::Ok, data)) => Ok(data),
        Ok((ack, _)) => Err(Error::Ack(ack as u8)),
        Err(0xFF) => Err(Error::Protocol), // parity error sentinel
        Err(e) => Err(Error::Ack(e)),
    }
}

/// Map a raw SWD write result onto `Error`.
fn swd_write_to_result(r: Result<Ack, u8>) -> Result<(), Error> {
    match r {
        Ok(Ack::Ok) => Ok(()),
        Ok(ack) => Err(Error::Ack(ack as u8)),
        Err(0xFF) => Err(Error::Protocol),
        Err(e) => Err(Error::Ack(e)),
    }
}
