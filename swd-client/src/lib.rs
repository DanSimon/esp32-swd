//! SWD for the ESP32-S3: a wire driver that clocks SWD over SPI2 (`SwdDriver`) and the
//! ADIv5 Debug Port layer above it (`Adiv5`). The caller hands the driver its pads
//! (`Pins`), its clock and, if it has one, an nRESET pad.
#![no_std]

pub mod adiv5;
mod swd;

pub use adiv5::Adiv5;
pub use swd::{Ack, MAX_CLOCK_HZ, MIN_CLOCK_HZ, Pins, Request, SwdDriver, clock_for};
