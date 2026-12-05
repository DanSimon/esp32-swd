"""What the suite has to know about particular chips before it can test a board at all:
whether to erase its whole flash, the boot block it needs ahead of the suite's image,
and where the image then starts."""

from __future__ import annotations

#: The RP2040's stage-2 boot code, run from SRAM by the boot ROM: it puts the flash
#: interface in plain 03h-read XIP mode, which every QSPI flash supports, and starts
#: the image through its vector table at `RP2040_IMAGE_OFFSET`. Assembled from:
#:
#:     ldr  r3, =0x18000000      @ XIP_SSI
#:     movs r1, #0
#:     str  r1, [r3, #0x08]      @ SSIENR = 0: disable
#:     movs r1, #4
#:     str  r1, [r3, #0x14]      @ BAUDR = 4: clk_sys / 4
#:     ldr  r1, =0x001f0300      @ CTRLR0: 32-bit frames, EEPROM read mode
#:     str  r1, [r3, #0x00]
#:     ldr  r1, =0x03000218      @ SPI_CTRLR0: cmd 0x03, 8-bit instruction, 24-bit address
#:     ldr  r0, =0x180000f4
#:     str  r1, [r0]
#:     movs r1, #0
#:     str  r1, [r3, #0x04]      @ CTRLR1 = 0: one frame per access
#:     movs r1, #1
#:     str  r1, [r3, #0x08]      @ SSIENR = 1: enable
#:     ldr  r0, =0x10000400      @ the image's vector table
#:     ldr  r1, =0xe000ed08      @ VTOR
#:     str  r0, [r1]
#:     ldmia r0, {r0, r1}
#:     msr  msp, r0
#:     bx   r1
_RP2040_BOOT2_CODE = bytes.fromhex(
    "0a4b002199600421596109491960094909480160002159600121996007480849"
    "086003c880f30888084700000000001800031f0018020003f400001800040010"
    "08ed00e0"
)
#: Where the image starts in an RP2040's flash: past the 256-byte boot block, on a
#: TAR auto-increment boundary so block reads of the image never wrap.
RP2040_IMAGE_OFFSET = 0x400


def _crc32_mpeg2(data: bytes) -> int:
    """The CRC the RP2040 boot ROM checks a boot block's last word against:
    polynomial 0x04C11DB7, initial value all ones, no reflection, no final XOR."""
    crc = 0xFFFF_FFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1) ^ 0x04C1_1DB7 if crc & 0x8000_0000 else crc << 1
            crc &= 0xFFFF_FFFF
    return crc


def _rp2040_boot2() -> bytes:
    """The 256-byte boot block: the code, zero-padded to 252 bytes, and its CRC."""
    code = _RP2040_BOOT2_CODE.ljust(252, b"\x00")
    return code + _crc32_mpeg2(code).to_bytes(4, "little")


def erase_all(chip: str) -> bool:
    """Whether the known state erases all of `chip`'s flash first. Not the
    RP2040's: probe-rs has no chip erase for it, so it erases the whole 128 MiB
    XIP window sector by sector (5 minutes, measured), and nothing calls for
    it: there's no debug lock to reopen, the boot block the image brings
    replaces the old one so no old code runs, and probe-rs's reset (through the
    Rescue DP) resets the whole chip, watchdog included."""
    return not chip.startswith("RP2040")


def image_offset(chip: str) -> int:
    """How far past the start of `chip`'s flash the suite's image goes."""
    return RP2040_IMAGE_OFFSET if chip.startswith("RP2040") else 0


def boot_block(chip: str) -> bytes:
    """What `chip` needs at the start of its flash to boot an image at
    `image_offset`: empty for a chip that boots straight from a vector table
    there."""
    return _rp2040_boot2() if chip.startswith("RP2040") else b""
