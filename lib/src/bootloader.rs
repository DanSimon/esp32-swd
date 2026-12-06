//! Update mode: a flag in RTC RAM asks the next boot to put the USB PHY on the chip's
//! USB-Serial-JTAG device, so `espflash` can flash the probe. A host request, a panic
//! and a hang (through a watchdog) all lead there.

use core::ptr::{addr_of_mut, read_volatile, write_volatile};
use core::sync::atomic::{AtomicBool, Ordering, fence};

use esp_hal::peripherals;
use esp_hal::ram;
use esp_hal::rtc_cntl::{Rtc, SocResetReason};
use esp_hal::system::reset_reason;
use esp_hal::timer::timg::Wdt;

/// Set to `MAGIC` to ask the next boot for update mode. Lives in RTC fast memory, which a
/// software reset keeps; accessed only volatile, since the write that matters is the last
/// thing before a reset.
#[ram(unstable(rtc_fast, persistent))]
static mut BOOT_FLAG: u32 = 0;

/// `BOOT_FLAG` value requesting update mode (anything else is a normal boot).
const MAGIC: u32 = 0xB007_10AD;

/// Set once `check_and_clear` finds this boot is for update mode.
static UPDATE_MODE: AtomicBool = AtomicBool::new(false);

fn flag() -> u32 {
    // SAFETY: a plain aligned word; single-core access, never through a reference.
    unsafe { read_volatile(addr_of_mut!(BOOT_FLAG)) }
}

/// Writes `BOOT_FLAG`, ordered before anything that follows (such as a reset).
fn set_flag(value: u32) {
    // SAFETY: as in `flag`.
    unsafe { write_volatile(addr_of_mut!(BOOT_FLAG), value) };
    fence(Ordering::SeqCst);
}

/// Asks for update mode and resets into it.
pub fn set_and_reset() -> ! {
    set_flag(MAGIC);
    esp_hal::system::software_reset()
}

/// Returns whether this boot is for update mode: asked for through `BOOT_FLAG`, or after
/// a hang tripped the watchdog. Clears the request, so the boot after it is a normal one.
pub fn check_and_clear() -> bool {
    if flag() == MAGIC || reset_reason() == Some(SocResetReason::CoreMwdt1) {
        UPDATE_MODE.store(true, Ordering::SeqCst);
        set_flag(0);
        true
    } else {
        false
    }
}

/// How long the executor may go without running before the watchdog resets the chip.
/// Must exceed the longest CMSIS-DAP command, which runs without an await: 3 s, the cap
/// on a transfer packet's WAIT retries (`PACKET_WAIT_LIMIT` in `dap::commands`) and on
/// a `DAP_SWJ_Pins` wait.
#[cfg(probe)]
const WATCHDOG_TIMEOUT: esp_hal::time::Duration = esp_hal::time::Duration::from_secs(5);

/// How often the feeder runs; well inside `WATCHDOG_TIMEOUT`, so only a stalled executor
/// lets it expire.
#[cfg(probe)]
const FEED_PERIOD: embassy_time::Duration = embassy_time::Duration::from_secs(1);

/// Arms TIMG1's watchdog to reset the system unless fed within `WATCHDOG_TIMEOUT`. Its
/// reset reason, `CoreMwdt1`, is its alone (the ROM uses TIMG0's watchdog, the bootloader
/// the RTC one), so `check_and_clear` can tell a hang from any other reset. Update mode
/// never arms it, so a hang there stays on USB-Serial-JTAG rather than looping.
#[cfg(probe)]
pub fn arm_watchdog(timg1: peripherals::TIMG1<'static>) -> Wdt<peripherals::TIMG1<'static>> {
    use esp_hal::timer::timg::{MwdtStage, TimerGroup};

    let mut wdt = TimerGroup::new(timg1).wdt;
    wdt.set_timeout(MwdtStage::Stage0, WATCHDOG_TIMEOUT);
    wdt.enable();
    wdt.feed();
    wdt
}

/// Feeds the watchdog forever. It shares the one executor with every other task, so
/// anything that spins without awaiting starves it and lets the watchdog fire.
#[cfg(probe)]
pub async fn feed_watchdog(mut wdt: Wdt<peripherals::TIMG1<'static>>) -> ! {
    loop {
        wdt.feed();
        embassy_time::Timer::after(FEED_PERIOD).await;
    }
}

/// Hands the USB PHY from the OTG controller (the CMSIS-DAP device) to the
/// USB-Serial-JTAG device, which `espflash` talks to.
pub fn select_serial_jtag_phy() {
    peripherals::LPWR::regs().usb_conf().modify(|_, w| {
        w.sw_hw_usb_phy_sel().clear_bit();
        w.sw_usb_phy_sel().clear_bit()
    });
}

/// Stops every watchdog. A panic before `esp_hal::init` finds the bootloader's RTC
/// watchdog still running, which would reset the chip out of `on_panic`'s spin.
fn disable_watchdogs() {
    // SAFETY: only called on the panic path, which never returns, so no other
    // owner of these peripherals runs again.
    let mut rtc = Rtc::new(unsafe { peripherals::LPWR::steal() });
    rtc.rwdt.disable();
    rtc.swd.disable();
    Wdt::<peripherals::TIMG0<'static>>::new().disable();
    Wdt::<peripherals::TIMG1<'static>>::new().disable();
}

/// Reboots into update mode, so the probe stays flashable without the BOOT button. If
/// this boot is already in or headed for update mode, a reset would only repeat the
/// panic, so instead it stops the watchdogs, puts USB-Serial-JTAG on the PHY itself and
/// spins; `espflash` can still reset and flash the chip from there.
pub fn on_panic() -> ! {
    if !UPDATE_MODE.load(Ordering::SeqCst) && flag() != MAGIC {
        set_and_reset();
    }
    set_flag(0);
    disable_watchdogs();
    select_serial_jtag_phy();
    loop {
        core::hint::spin_loop();
    }
}
