//! DAP layer root: the SWD driver, the ADIv5 DP layer and CMSIS-DAP commands above
//! it, and the probe state they run against (`probe.rs`). A `test-swd` build uses only
//! the SWD driver.

#[cfg(probe)]
pub mod adiv5;
#[cfg(probe)]
pub mod commands;
#[cfg(probe)]
mod probe;
pub mod swd; // SWD protocol types (Ack, Request) and the SPI-backed SwdDriver

#[cfg(probe)]
pub use probe::*;
