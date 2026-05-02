"""
Patch decompressed GameCube-edition Ocarina of Time ROMs so the Nintendo
boot logo update routine runs again.

Summary
-------
The input must be a decompressed ROM.

The GC releases still enter the startup mode that can draw the Nintendo logo,
but the per-frame update routine was reduced to a 16-byte stub:

    240E0001  A08E01E1  03E00008  00000000

That stub writes 1 to the state byte at +0x1E1 and immediately returns. Since
that byte is the leave-logo-mode flag, the game advances to the title setup
almost instantly and the logo sequence is never allowed to play.

The full replacement routine is larger than the 16-byte stub, so the patch uses
a trampoline:

    original routine address:
        j <code cave RAM address>
        nop

The jump targets zero-filled padding inside the always-loaded code segment. The
injected routine updates the boot-logo state fields each frame, then returns to
the original caller with jr ra. No segment resizing or DMA-table changes are
needed.
"""

from __future__ import annotations

import argparse
import struct
from dataclasses import dataclass
from pathlib import Path


# The code segment ROM/RAM mapping differs between versions.
#
# This matters because a MIPS j instruction targets a RAM address, not a ROM
# offset. GC-EU and GC-EU-MQ use code RAM start 0x80010F00, while GC-US and
# GC-US-MQ use 0x80010EE0.
TITLE_RAM_START = 0x80800000


@dataclass(frozen=True)
class RomProfile:
    name: str
    build_data_signature: bytes
    code_rom_start: int
    code_ram_start: int
    consolelogo_calc_rom: int
    cave_rom: int

    @property
    def cave_ram(self) -> int:
        return self.code_ram_start + (self.cave_rom - self.code_rom_start)

    @property
    def jump_to_cave(self) -> int:
        # MIPS j instruction:
        #
        #   opcode = 2
        #   instr_index = (target & 0x0FFFFFFF) >> 2
        return (2 << 26) | ((self.cave_ram & 0x0FFFFFFF) >> 2)


PROFILES = [
    RomProfile(
        name="gc-eu",
        build_data_signature=bytes.fromhex(
            "7A656C6461407372643032326A00000030332D30322D32312032303A31323A3233"
        ),
        code_rom_start=0x00A88000,
        code_ram_start=0x80010F00,
        consolelogo_calc_rom=0x00B8A250,
        cave_rom=0x00B59FEC,
    ),
    RomProfile(
        name="gc-eu-mq",
        build_data_signature=bytes.fromhex(
            "7A656C6461407372643032326A00000030332D30322D32312032303A33373A3139"
        ),
        code_rom_start=0x00A88000,
        code_ram_start=0x80010F00,
        consolelogo_calc_rom=0x00B8A230,
        cave_rom=0x00B59FCC,
    ),
    RomProfile(
        name="gc-us",
        build_data_signature=bytes.fromhex(
            "7A656C6461407372643032326A00000030322D31322D31392031333A32383A3039"
        ),
        code_rom_start=0x00A86000,
        code_ram_start=0x80010EE0,
        consolelogo_calc_rom=0x00B8AA60,
        cave_rom=0x00B5A68C,
    ),
    RomProfile(
        name="gc-us-mq",
        build_data_signature=bytes.fromhex(
            "7A656C6461407372643032326A00000030322D31322D31392031343A30353A3432"
        ),
        code_rom_start=0x00A86000,
        code_ram_start=0x80010EE0,
        consolelogo_calc_rom=0x00B8AA40,
        cave_rom=0x00B5A66C,
    ),
]

ORIGINAL_STUB = [
    0x240E0001,  # li    t6, 1
    0xA08E01E1,  # sb    t6, 0x1E1(a0)
    0x03E00008,  # jr    ra
    0x00000000,  # nop
]

# MIPS j instructions are absolute within the current 256 MB region:
#
#   opcode = 2
#   instr_index = (target & 0x0FFFFFFF) >> 2
#
# For gc-eu, target 0x800E2EEC becomes instr_index 0x00038BBB:
#
#   (2 << 26) | 0x00038BBB = 0x08038BBB
#
# gc-eu-mq places the cave 0x20 bytes earlier:
#
#   target = 0x800E2ECC
#   j      = 0x08038BB3
#
# gc-us and gc-us-mq use another zero-filled area and another code RAM base:
#
#   code ROM start = 0x00A86000
#   code RAM start = 0x80010EE0
#   gc-us cave RAM = 0x800E556C, j = 0x0803955B
#   gc-us-mq cave  = 0x800E554C, j = 0x08039553
#
# j does not write to ra. The caller already reached the original routine with
# jal, so ra still points back to the correct return address. The trampoline
# only moves execution to the cave.
def make_trampoline(profile: RomProfile) -> list[int]:
    return [
        profile.jump_to_cave,  # j profile.cave_ram
        0x00000000,  # nop, delay slot. MIPS always executes the delay slot.
        0x00000000,  # padding over the rest of the old 16-byte function
        0x00000000,  # padding
    ]

# Replacement boot-logo state update routine.
#
# This code is position-independent. It does not use absolute addresses; every
# state access is relative to a0, which points at the active boot-logo state
# object. That makes it safe to place the routine in code-segment padding even
# though the original 16-byte stub lives in the title overlay.
#
# Local labels for the state offsets touched by the routine:
#
#   0x1D4 hold_subtimer   s16  secondary timer used while the logo is visible
#   0x1D6 cover_alpha     s16  black cover alpha, 255=black, 0=visible
#   0x1D8 alpha_step      s16  negative during fade-in, positive during fade-out
#   0x1DA hold_timer      s16  number of frames to keep the logo fully visible
#   0x1DC scroll_counter  s16  texture-scroll counter
#   0x1DE scroll_value    s16  texture-scroll value, scroll_counter & 0x7F
#   0x1E1 exit_flag       u8   nonzero when the logo mode should end
#
CAVE_CODE = [
    0x848201D6,  # lh    v0, 0x1D6(a0)   ; v0 = cover_alpha
    0x54400010,  # bnezl v0, .fade        ; if cover_alpha != 0, run fade step
    0x848901D8,  # lh    t1, 0x1D8(a0)   ; delay: t1 = alpha_step
    0x848301DA,  # lh    v1, 0x1DA(a0)   ; v1 = hold_timer
    0x5060000D,  # beqzl v1, .fade        ; if hold timer is done, fade out
    0x848901D8,  # lh    t1, 0x1D8(a0)   ; delay: t1 = alpha_step
    0x848E01D4,  # lh    t6, 0x1D4(a0)   ; t6 = hold_subtimer
    0x2478FFFF,  # addiu t8, v1, -1      ; hold_timer - 1
    0xA49801DA,  # sh    t8, 0x1DA(a0)   ; hold_timer--
    0x25CFFFFF,  # addiu t7, t6, -1      ; hold_subtimer - 1
    0xA48F01D4,  # sh    t7, 0x1D4(a0)   ; hold_subtimer--
    0x849901D4,  # lh    t9, 0x1D4(a0)   ; reload hold_subtimer
    0x24080190,  # li    t0, 400         ; reset value for hold_subtimer
    0x57200013,  # bnezl t9, .scroll      ; if hold_subtimer != 0, skip reset
    0x848201DC,  # lh    v0, 0x1DC(a0)   ; delay: v0 = scroll_counter
    0x10000010,  # b     .scroll          ; go update texture scroll
    0xA48801D4,  # sh    t0, 0x1D4(a0)   ; delay: hold_subtimer = 400
    0x848901D8,  # lh    t1, 0x1D8(a0)   ; .fade: t1 = alpha_step
    0x240B0003,  # li    t3, 3           ; positive fade speed
    0x00495021,  # addu  t2, v0, t1      ; cover_alpha += alpha_step
    0xA48A01D6,  # sh    t2, 0x1D6(a0)   ; store cover_alpha
    0x848201D6,  # lh    v0, 0x1D6(a0)   ; reload cover_alpha
    0x1C400004,  # bgtz  v0, .check_high ; if > 0, check upper clamp
    0x284100FF,  # slti  at, v0, 255     ; delay: at = cover_alpha < 255
    0xA48001D6,  # sh    zero, 0x1D6(a0) ; clamp cover_alpha to 0
    0x10000006,  # b     .scroll          ; continue, logo now fully visible
    0xA48B01D8,  # sh    t3, 0x1D8(a0)   ; delay: alpha_step = +3
    0x14200004,  # bnez  at, .scroll      ; if cover_alpha < 255, keep fading
    0x240C00FF,  # li    t4, 255         ; upper clamp value
    0x240D0001,  # li    t5, 1           ; exit_flag = 1
    0xA48C01D6,  # sh    t4, 0x1D6(a0)   ; cover_alpha = 255
    0xA08D01E1,  # sb    t5, 0x1E1(a0)   ; exit_flag = 1
    0x848201DC,  # lh    v0, 0x1DC(a0)   ; .scroll: v0 = scroll_counter
    0x304E007F,  # andi  t6, v0, 0x7F    ; scroll_value = scroll_counter & 0x7F
    0x244F0001,  # addiu t7, v0, 1       ; scroll_counter + 1
    0xA48E01DE,  # sh    t6, 0x1DE(a0)   ; store scroll_value
    0xA48F01DC,  # sh    t7, 0x1DC(a0)   ; store scroll_counter
    0x03E00008,  # jr    ra              ; return to caller
    0x00000000,  # nop                   ; delay slot
]


def words_to_bytes(words: list[int]) -> bytes:
    return b"".join(struct.pack(">I", word) for word in words)


def format_words(blob: bytes) -> str:
    return " ".join(f"{word:08X}" for word in struct.unpack(f">{len(blob) // 4}I", blob))


def detect_profile(data: bytes) -> RomProfile:
    matches = [profile for profile in PROFILES if profile.build_data_signature in data]

    if len(matches) == 1:
        return matches[0]

    if not matches:
        known = ", ".join(profile.name for profile in PROFILES)
        raise SystemExit(f"Could not identify ROM via build-data. Known profiles: {known}")

    names = ", ".join(profile.name for profile in matches)
    raise SystemExit(f"ROM unexpectedly matched multiple profiles: {names}")


def patch(input_rom: Path, output_rom: Path) -> None:
    data = bytearray(input_rom.read_bytes())
    profile = detect_profile(bytes(data))

    # Safety check 1: make sure the expected 16-byte logo-update stub is
    # present. If the input is another version, or if it was already patched,
    # blindly writing here would corrupt unrelated code.
    expected_stub = words_to_bytes(ORIGINAL_STUB)
    found_stub = bytes(data[profile.consolelogo_calc_rom : profile.consolelogo_calc_rom + len(expected_stub)])
    if found_stub != expected_stub:
        raise SystemExit(
            "Refusing to patch: ConsoleLogo_Calc stub did not match.\n"
            f"Profile:  {profile.name}\n"
            f"Expected: {format_words(expected_stub)}\n"
            f"Found:    {format_words(found_stub)}"
        )

    # Safety check 2: make sure the selected code cave is still unused. This
    # patch depends on that zero padding; if another patch has already written
    # code there, refusing is safer than stacking code on top of it.
    cave_len = len(CAVE_CODE) * 4
    cave = bytes(data[profile.cave_rom : profile.cave_rom + cave_len])
    if cave != b"\0" * cave_len:
        raise SystemExit(f"Refusing to patch: cave at 0x{profile.cave_rom:08X} is not zero-filled.")

    # Write 1: replace the 16-byte GC function body with a jump to the cave.
    trampoline = make_trampoline(profile)
    data[profile.consolelogo_calc_rom : profile.consolelogo_calc_rom + len(expected_stub)] = words_to_bytes(trampoline)

    # Write 2: place the full calc routine in code-segment padding.
    data[profile.cave_rom : profile.cave_rom + cave_len] = words_to_bytes(CAVE_CODE)

    output_rom.parent.mkdir(parents=True, exist_ok=True)
    output_rom.write_bytes(data)

    target = ((TITLE_RAM_START + 4) & 0xF0000000) | ((trampoline[0] & 0x03FFFFFF) << 2)
    print(f"Wrote:       {output_rom}")
    print(f"Profile:    {profile.name}")
    print(f"Trampoline: 0x{profile.consolelogo_calc_rom:08X} -> RAM 0x{target:08X}")
    print(f"Cave:       ROM 0x{profile.cave_rom:08X} / RAM 0x{profile.cave_ram:08X}")
    print(f"Cave bytes: {cave_len}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_rom", type=Path)
    parser.add_argument("output_rom", type=Path)
    args = parser.parse_args()
    patch(args.input_rom, args.output_rom)


if __name__ == "__main__":
    main()
