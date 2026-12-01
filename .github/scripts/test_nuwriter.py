import io
import json
import mmap
import os
import runpy
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import nuwriter
import ch341_reset_uart


def fixture_config(resource_dir=None):
    image_settings = {
        "run": "program", "image_num": "1", "image0_type": "data", "image0_path": "image.bin",
        "image0_exe_addr": "0", "image0_start_offset": "0", "read_path": "read.bin",
        "read_start_blocks": "0", "read_offset_blocks": "10", "erase_all": "yes",
        "erase_start_blocks": "0", "erase_offset_blocks": "10", "using_user_defined": "no",
    }
    settings = {mode: dict(image_settings) for mode in ("NAND", "SPINAND", "SPINOR", "SD")}
    settings["RUN"] = {"mode": "SPINAND", "pack": "no", "all_device": "no"}
    settings["DDR"] = {"ddr": "NUC980DF61YC.ini"}
    settings["SDRAM"] = {"option": "download", "sdram_path": "image.bin", "exe_addr": "0x8000", "using_dtb": "no"}
    settings["NAND"].update(blockperflash="1024", pageperblock="64")
    settings["SPINOR"].update(quad_read_command="0x6b", read_status_command="0x35",
                              write_status_command="0x31", status_value="2", dummy_bytes="1")
    settings["SPINAND"].update(page_size="2048", spare_area="64", blockperflash="1024",
                               pageperflash="64", multichip="0", quad_read_command="0x6b",
                               read_status_command="0xff", write_status_command="0xff",
                               status_value="0xff", dummy_bytes="1")
    settings["SD"].update(reserved_size="1024;", using_format="yes", partition_num="3",
                          partition1_size="1024", partition2_size="1024", partition3_size="0")
    return nuwriter.RunConfig(None, resource_dir=resource_dir, settings=settings)


class USBTraceControlTests(unittest.TestCase):
    def test_disabled_trace_does_not_format_arguments_or_payload(self):
        class UnexpectedFormatting:
            def __str__(self):
                raise AssertionError("Disabled trace formatted an argument")

            def __getitem__(self, key):
                raise AssertionError("Disabled trace inspected the payload")

        with patch.dict(nuwriter.os.environ), patch.object(nuwriter.sys, "stderr", io.StringIO()) as output:
            os.environ.pop("NUWRITER_TRACE_CONTROL", None)
            transport = nuwriter.UsbTransport(Mock())
            value = UnexpectedFormatting()
            transport.log("hidden %s", value, data=value)
            self.assertEqual(output.getvalue(), "")

    def test_shared_trace_control_switches_live_and_overrides_cli_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace-control"
            path.write_bytes(b"\x00")
            with path.open("r+b") as control, mmap.mmap(control.fileno(), 1) as state, \
                 patch.dict(nuwriter.os.environ, {"NUWRITER_TRACE_CONTROL": str(path)}), \
                 patch.object(nuwriter.sys, "stderr", io.StringIO()) as output:
                transport = nuwriter.UsbTransport(Mock(), trace=True)
                try:
                    transport.log("hidden before show")
                    state[0] = 1
                    transport.log("BULK IN completed length=%d", 4, data=b"\x89\x00\x00\x00")
                    state[0] = 0
                    transport.log("hidden after hide")
                    self.assertEqual(output.getvalue(), "USB BULK IN completed length=4 data=89 00 00 00\n")
                    transport.device.assert_not_called()
                finally:
                    transport.trace_control.close()


    def test_trace_uses_each_transports_actual_device_path(self):
        devices = [SimpleNamespace(bus=2, port_numbers=(4, 2, 2), address=7),
                   SimpleNamespace(bus=2, port_numbers=(4, 2, 3), address=8)]
        with patch.dict(nuwriter.os.environ), patch.object(nuwriter.sys, "stderr", io.StringIO()) as output:
            os.environ.pop("NUWRITER_TRACE_CONTROL", None)
            transports = [nuwriter.UsbTransport(device, trace=True) for device in devices]
            for transport in transports:
                transport.log("CONTROL OUT request=0xb0 value=0x0080 index=0 length=0")
                transport.log("BULK IN completed length=4", data=b"\x89\x00\x00\x00")
            lines = output.getvalue().splitlines()
            self.assertEqual(lines[0], "USB (2:4.2.2) CONTROL OUT request=0xb0 value=0x0080 index=0 length=0")
            self.assertTrue(lines[1].startswith("USB (2:4.2.2) BULK IN completed"))
            self.assertTrue(lines[2].startswith("USB (2:4.2.3) CONTROL OUT"))
            self.assertTrue(lines[3].startswith("USB (2:4.2.3) BULK IN completed"))

    def test_disabled_trace_does_not_query_device_path(self):
        with patch.dict(nuwriter.os.environ), patch.object(nuwriter, "device_path") as path:
            os.environ.pop("NUWRITER_TRACE_CONTROL", None)
            transport = nuwriter.UsbTransport(Mock())
            transport.log("CONTROL OUT completed")
            path.assert_not_called()


class PackVerificationTests(unittest.TestCase):
    def prepared_pack(self, children):
        data = b""
        for offset, kind, payload in children:
            data += struct.pack("<4I", len(payload), offset, kind, 0xFFFFFFFF) + payload
        allocation = ((16 + len(data) + 0xFFFF) // 0x10000) * 0x10000
        data = struct.pack("<4I", 5, allocation, len(children), 0xFFFFFFFF) + data
        return nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))

    def config(self, mode):
        config = fixture_config()
        config.mode = mode
        config.ini.remove_section("DDR")
        return config

    def test_pack_verify_reads_data_and_environment_with_media_specific_tails(self):
        first = bytes(range(256)) * 16 + b"tail"
        environment = b"env"
        prepared = self.prepared_pack([(0x100000, 0, first), (0x200000, 1, environment)])
        for mode in ("SPINAND", "NAND", "SPINOR", "SD"):
            with self.subTest(mode=mode):
                transport = Mock()
                transport.timeout = 10000
                chunks = [first[:4096], first[4096:], environment]
                transport.read.side_effect = [chunk if mode == "SPINOR" else chunk.ljust(4096, b"\xff") for chunk in chunks]
                with patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
                    writer = nuwriter.Nuc980Writer(self.config(mode), transport)
                    writer.verify_pack(prepared)
                expected_header = writer.header(7, file_length=len(first), kind=0, offset=0x100000, number=2)
                self.assertEqual(transport.write.call_args_list[0].args, (expected_header,))
                self.assertEqual(transport.expect.call_count, 3)
                acknowledgement = {"NAND": 0x83, "SPINAND": 0x89, "SPINOR": 0x85, "SD": 0x85}[mode]
                self.assertEqual(transport.expect.call_args.args, (acknowledgement,))
                self.assertEqual([call.args[0] for call in transport.read.call_args_list],
                                 [4096, 4, 3] if mode == "SPINOR" else [4096, 4096, 4096])
                self.assertIn("100%", output.getvalue())

    def test_pack_verify_loader_sends_ddr_length_and_skips_partition_metadata(self):
        executable = b"boot code"
        loader = b" TVN" + bytes(28) + struct.pack("<II", 0xAA55AA55, 2) + bytes(24) + executable
        partition = nuwriter.partition_payload({"count": 1, "reserved_size": 8, "sizes": [0]})
        prepared = self.prepared_pack([(0x400, 2, loader), (0xFFFFFFFF, 3, partition)])
        transport = Mock()
        transport.timeout = 10000
        transport.read.return_value = executable.ljust(4096, b"\xff")
        with patch.object(nuwriter.sys, "stdout", io.StringIO()):
            writer = nuwriter.Nuc980Writer(self.config("SD"), transport)
            writer.verify_pack(prepared)
        self.assertEqual(transport.write.call_args_list[0].args,
                         (writer.header(7, file_length=len(loader), kind=2, offset=0x400, number=1),))
        self.assertEqual(transport.write.call_args_list[2].args, (struct.pack("<I", 32),))
        self.assertEqual(transport.expect.call_count, 3)
        self.assertEqual(transport.read.call_count, 1)
        self.assertEqual(transport.read.call_args.args, (4096,))

    def test_pack_verify_real_sample_loaders_match_raw_executables(self):
        sample = Path(nuwriter.__file__).resolve().parent / "sample"
        cases = (("SPINAND", "nuwriter-pack-spinand.bin", "u-boot-spl.bin"),
                 ("SD", "nuwriter-pack-sd.bin", "u-boot-sd.bin"))
        for mode, filename, source in cases:
            with self.subTest(mode=mode):
                header, payload, kind = nuwriter.parse_pack((sample / filename).read_bytes())[0]
                offset = struct.unpack_from("<I", header, 4)[0]
                expected = (sample / source).read_bytes()
                prepared = self.prepared_pack([(offset, kind, payload)])
                transport = Mock(timeout=10000)
                transport.read.side_effect = [expected[index:index + 4096].ljust(4096, b"\xff")
                                             for index in range(0, len(expected), 4096)]
                with patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
                    nuwriter.Nuc980Writer(self.config(mode), transport).verify_pack(prepared)
                self.assertEqual(transport.write.call_args_list[2].args, (struct.pack("<I", 320),))
                self.assertEqual(transport.read.call_count, (len(expected) + 4095) // 4096)
                self.assertIn("100%", output.getvalue())

    def test_pack_verify_mismatch_sends_zero_ack_and_never_completes(self):
        prepared = self.prepared_pack([(0x100000, 0, b"expected")])
        transport = Mock()
        transport.timeout = 10000
        transport.read.return_value = b"different".ljust(4096, b"\xff")
        with patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
            with self.assertRaisesRegex(nuwriter.NuWriterError, "image 0, data offset 0x0"):
                nuwriter.Nuc980Writer(self.config("SPINAND"), transport).verify_pack(prepared)
        self.assertEqual(transport.write.call_args_list[-1].args, (bytes(4),))
        self.assertNotIn("100%", output.getvalue())

    def test_pack_verify_timeout_stops_before_another_read(self):
        prepared = self.prepared_pack([(0x100000, 0, b"data")])
        transport = Mock()
        writer = nuwriter.Nuc980Writer(self.config("SPINAND"), transport, operation_timeout=500)
        with patch.object(nuwriter.time, "monotonic", side_effect=[0, 1]), \
             patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
            with self.assertRaisesRegex(nuwriter.NuWriterError, "Pack Verify timed out"):
                writer.verify_pack(prepared)
        transport.read.assert_not_called()
        self.assertNotIn("100%", output.getvalue())

    def test_pack_verify_bad_ack_stops_before_readback(self):
        prepared = self.prepared_pack([(0x100000, 0, b"data")])
        transport = Mock()
        transport.expect.side_effect = nuwriter.NuWriterError("Unexpected ACK")
        with self.assertRaisesRegex(nuwriter.NuWriterError, "Unexpected ACK"):
            nuwriter.Nuc980Writer(self.config("SPINAND"), transport).verify_pack(prepared)
        transport.read.assert_not_called()


class MassProductionTests(unittest.TestCase):
    def prepared(self):
        data = struct.pack("<4I", 5, 0x10000, 1, 0xFFFFFFFF) + struct.pack("<4I", 3, 0, 0, 0xFFFFFFFF) + b"abc"
        return nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))

    def config(self, mode="SPINAND"):
        config = fixture_config()
        config.mode = mode
        config.operation = "program_verify"
        config.ini.remove_section("DDR")
        return config

    def test_mass_pack_single_board_executes_erase_burn_verify_protocol(self):
        transport = Mock()
        transport.timeout = 10000
        transport.read_word.side_effect = [0x89, 8, 0, 7] + [0] * 5
        transport.read.return_value = b"abc".ljust(4096, b"\xff")
        writer = nuwriter.Nuc980Writer(self.config(), transport)
        writer.info = {"spinand_page_size": 2048, "spinand_page_per_block": 64, "spinand_block_count": 8}
        with patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
            writer.run_mass_pack(self.prepared(), "2:4.2.2")
        headers = [call.args[0] for call in transport.write.call_args_list if len(call.args[0]) == 56]
        self.assertEqual([struct.unpack_from("<I", header)[0] for header in headers], [2, 5, 7])
        events = [json.loads(line[3:]) for line in output.getvalue().splitlines() if line.startswith("MP ")]
        self.assertEqual([event["stage"] for event in events if event["status"] == "Passed"],
                         ["Prepare", "Erase", "Burn", "Verify", "Result"])
        self.assertTrue(all(event["device"] == "2:4.2.2" for event in events))

    def test_mass_pack_skips_separate_erase_for_spinor_and_sd(self):
        for mode in ("SPINOR", "SD"):
            with self.subTest(mode=mode):
                writer = nuwriter.Nuc980Writer(self.config(mode), Mock())
                writer.validate_write = Mock()
                writer.erase = Mock()
                writer.program_pack = Mock()
                writer.verify_pack = Mock()
                with patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
                    writer.run_mass_pack(self.prepared(), "1:2")
                writer.erase.assert_not_called()
                writer.program_pack.assert_called_once()
                writer.verify_pack.assert_called_once()
                self.assertIn('"status": "Skipped"', output.getvalue())

    def test_mass_pack_validation_or_erase_failure_never_starts_burning(self):
        for stage in ("Prepare", "Erase"):
            with self.subTest(stage=stage):
                writer = nuwriter.Nuc980Writer(self.config(), Mock())
                writer.validate_write = Mock(side_effect=nuwriter.NuWriterError("invalid capacity") if stage == "Prepare" else None)
                writer.erase = Mock(side_effect=nuwriter.NuWriterError("erase failed") if stage == "Erase" else None)
                writer.program_pack = Mock()
                writer.verify_pack = Mock()
                with patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
                    with self.assertRaises(nuwriter.NuWriterError):
                        writer.run_mass_pack(self.prepared(), "1:2")
                writer.program_pack.assert_not_called()
                writer.verify_pack.assert_not_called()
                self.assertIn(f'"stage": "{stage}", "status": "Failed"', output.getvalue())

    def test_mass_pack_cli_continues_next_board_after_failure(self):
        devices = [SimpleNamespace(bus=1, port_numbers=(2,), address=2),
                   SimpleNamespace(bus=1, port_numbers=(3,), address=3)]
        config = SimpleNamespace(chip="nuc980", profile=nuwriter.NUC980_PROFILE,
                                 pack=False, initialize=False, all_devices=True, mode="SPINAND", operation="program_verify")
        prepared = [self.prepared()]
        sessions = [Mock(), Mock()]
        writers = [Mock(), Mock()]
        for writer in writers:
            writer.get_info.return_value = {"nand_page_size": 2048, "spinand_page_size": 2048, "emmc_blocks": 0}
        writers[0].run_mass_pack.side_effect = nuwriter.NuWriterError("first board failed")
        with patch.object(nuwriter, "config_from_arguments", return_value=config), \
             patch.object(nuwriter, "preflight", return_value=prepared), \
             patch.object(nuwriter, "discover_devices", return_value=devices), \
             patch.object(nuwriter, "UsbSession", side_effect=sessions) as session_class, \
             patch.object(nuwriter, "NucWriter", side_effect=writers), \
             patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
            session_class.device_identity.side_effect = lambda device: (device.bus, device.port_numbers)
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-m", "-w", "spinand", "pack.bin", "-o", "verify"]), 1)
        writers[1].run_mass_pack.assert_called_once_with(prepared[0], "1:3")
        for session in sessions:
            session.close.assert_called_once()
        self.assertIn('"device": "1:2", "stage": "Result", "status": "Failed"', output.getvalue())


class WindowsDllPathTests(unittest.TestCase):
    def test_windows_dll_directory_is_absolute_and_added_once(self):
        with tempfile.TemporaryDirectory(prefix="nuwriter DLL ! ") as directory:
            root = Path(directory).resolve()
            driver = root / "driver"
            driver.mkdir()
            (driver / "libusb-1.0.dll").write_bytes(b"mock DLL")
            original = "existing-first" + os.pathsep + "existing-second"
            with patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                 patch.object(nuwriter.sys, "platform", "win32"), \
                 patch.dict(nuwriter.os.environ, {"PATH": original}):
                nuwriter.configure_libusb_path()
                expected = str(driver) + os.pathsep + original
                self.assertEqual(os.environ["PATH"], expected)
                nuwriter.configure_libusb_path()
                self.assertEqual(os.environ["PATH"], expected)

    def test_windows_existing_directory_matches_case_quotes_and_trailing_separator(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            driver = root / "driver"
            driver.mkdir()
            (driver / "libusb-1.0.dll").write_bytes(b"mock DLL")
            original = '"' + str(driver).upper() + '\\"' + os.pathsep + "existing"
            with patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                 patch.object(nuwriter.sys, "platform", "win32"), \
                 patch.dict(nuwriter.os.environ, {"PATH": original}):
                nuwriter.configure_libusb_path()
                self.assertEqual(os.environ["PATH"], original)

    def test_windows_missing_or_empty_path_is_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            driver = root / "driver"
            driver.mkdir()
            (driver / "libusb-1.0.dll").write_bytes(b"mock DLL")
            for existing in (None, ""):
                with self.subTest(existing=existing), \
                     patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                     patch.object(nuwriter.sys, "platform", "win32"), \
                     patch.dict(nuwriter.os.environ):
                    if existing is None:
                        os.environ.pop("PATH", None)
                    else:
                        os.environ["PATH"] = existing
                    nuwriter.configure_libusb_path()
                    self.assertEqual(os.environ["PATH"], str(driver))

    def test_windows_missing_dll_keeps_existing_search_path(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(nuwriter, "__file__", str(Path(directory) / "nuwriter.py")), \
             patch.object(nuwriter.sys, "platform", "win32"), \
             patch.dict(nuwriter.os.environ, {"PATH": "existing"}):
            nuwriter.configure_libusb_path()
            self.assertEqual(os.environ["PATH"], "existing")

    def test_non_windows_does_not_change_path_or_inspect_dll(self):
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform), \
                 patch.object(nuwriter.sys, "platform", platform), \
                 patch.dict(nuwriter.os.environ, {"PATH": "existing"}), \
                 patch.object(Path, "is_file") as is_file:
                nuwriter.configure_libusb_path()
                self.assertEqual(os.environ["PATH"], "existing")
                is_file.assert_not_called()

    def test_discovery_configures_path_before_loading_pyusb(self):
        events = []
        core = Mock()
        def find(**arguments):
            events.append("find")
            return []
        def import_module(name):
            events.append(name)
            return core
        core.find.side_effect = find
        with patch.object(nuwriter, "configure_libusb_path", side_effect=lambda: events.append("path")), \
               patch.object(nuwriter, "get_usb_backend", return_value=None), \
             patch.object(nuwriter.importlib, "import_module", side_effect=import_module):
            self.assertEqual(nuwriter.discover_devices(), [])
        self.assertEqual(events, ["path", "usb.core", "find"])
        core.find.assert_called_once_with(idVendor=0x0416, idProduct=0x5963, find_all=True)

    def test_windows_discovery_passes_the_bundled_backend_to_pyusb(self):
        core = Mock()
        core.find.return_value = []
        backend = Mock()
        with patch.object(nuwriter, "configure_libusb_path"), \
             patch.object(nuwriter.importlib, "import_module", return_value=core), \
             patch.object(nuwriter, "get_usb_backend", return_value=backend):
            self.assertEqual(nuwriter.discover_devices(), [])
        core.find.assert_called_once_with(idVendor=0x0416, idProduct=0x5963, find_all=True, backend=backend)

    def test_windows_backend_uses_absolute_dll_path_even_when_locator_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            driver = root / "driver"
            driver.mkdir()
            dll = driver / "libusb-1.0.dll"
            dll.write_bytes(b"mock DLL")
            module = Mock()
            expected = Mock()
            module.get_backend.return_value = expected
            with patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                 patch.object(nuwriter.sys, "platform", "win32"), \
                 patch.object(nuwriter, "validate_libusb_dll") as validate, \
                 patch.object(nuwriter.importlib, "import_module", return_value=module):
                self.assertIs(nuwriter.get_usb_backend(), expected)
            validate.assert_called_once_with()
            locator = module.get_backend.call_args.kwargs["find_library"]
            self.assertEqual(locator("usb-1.0"), str(dll))
            self.assertEqual(locator("libusb-1.0"), str(dll))
            module.get_backend.return_value = None
            with patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                 patch.object(nuwriter.sys, "platform", "win32"), \
                 patch.object(nuwriter, "validate_libusb_dll"), \
                 patch.object(nuwriter.importlib, "import_module", return_value=module):
                with self.assertRaisesRegex(nuwriter.NuWriterError, "Cannot initialize PyUSB"):
                    nuwriter.get_usb_backend()

    def test_dll_validation_reports_native_load_error_without_usb_access(self):
        import ctypes
        with patch.object(nuwriter.sys, "platform", "win32"), \
             patch.object(ctypes, "WinDLL", create=True, side_effect=OSError("missing native dependency")), \
             patch.object(nuwriter, "discover_devices") as discover:
            with self.assertRaisesRegex(nuwriter.NuWriterError, "missing native dependency"):
                nuwriter.validate_libusb_dll()
        discover.assert_not_called()

    def test_dll_validation_checks_pyusb_symbols_without_initializing_usb(self):
        import ctypes
        library = Mock()
        module = Mock()
        with patch.object(nuwriter.sys, "platform", "win32"), \
             patch.object(ctypes, "WinDLL", create=True, return_value=library), \
             patch.object(nuwriter.importlib, "import_module", return_value=module):
            nuwriter.validate_libusb_dll()
        module._setup_prototypes.assert_called_once_with(library)
        module.get_backend.assert_not_called()
        library.libusb_init.assert_not_called()

    def test_offline_check_does_not_configure_dll_path(self):
        with patch.object(nuwriter, "configure_libusb_path") as configure, \
             patch.object(nuwriter, "discover_devices") as discover, \
             patch.object(nuwriter, "run_pre_attach_hook") as hook, \
             patch.object(nuwriter.sys, "stdout", io.StringIO()):
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-a", "NUC980DK71YC.ini", "--check"]), 0)
        configure.assert_not_called()
        discover.assert_not_called()
        hook.assert_not_called()


class SystemLibusbTests(unittest.TestCase):
    def test_linux_uses_soname_when_library_locator_cannot_find_libusb(self):
        import ctypes
        import ctypes.util
        library, module = Mock(), Mock()
        with patch.object(sys, "platform", "linux"), \
             patch.object(ctypes.util, "find_library", return_value=None), \
             patch.object(ctypes, "CDLL", return_value=library) as load, \
             patch.object(nuwriter.importlib, "import_module", return_value=module):
            self.assertEqual(nuwriter.validate_libusb_library(), "libusb-1.0.so.0")
        load.assert_called_once_with("libusb-1.0.so.0")
        module._setup_prototypes.assert_called_once_with(library)
        module.get_backend.assert_not_called()
        library.libusb_init.assert_not_called()

    def test_macos_tries_the_other_homebrew_prefix_after_wrong_architecture(self):
        import ctypes
        import ctypes.util
        library, module = Mock(), Mock()
        with patch.object(sys, "platform", "darwin"), \
             patch.object(ctypes.util, "find_library", return_value=None), \
             patch.object(ctypes, "CDLL", side_effect=[OSError("incompatible architecture"), library]) as load, \
             patch.object(nuwriter.importlib, "import_module", return_value=module):
            self.assertEqual(nuwriter.validate_libusb_library(), "/usr/local/lib/libusb-1.0.dylib")
        self.assertEqual([call.args[0] for call in load.call_args_list],
                         ["/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib"])
        library.libusb_init.assert_not_called()

    def test_system_loader_error_includes_paths_native_error_and_platform_hint(self):
        import ctypes
        import ctypes.util
        for system, hint in (("linux", "libusb-1.0-0"), ("darwin", "brew install libusb")):
            with self.subTest(system=system), patch.object(sys, "platform", system), \
                 patch.object(ctypes.util, "find_library", return_value=None), \
                 patch.object(ctypes, "CDLL", side_effect=OSError("undefined symbol: native_dependency")), \
                 patch.object(nuwriter.importlib, "import_module", return_value=Mock()):
                with self.assertRaises(nuwriter.NuWriterError) as raised:
                    nuwriter.validate_libusb_library()
                self.assertIn(hint, str(raised.exception))
                self.assertIn("undefined symbol: native_dependency", str(raised.exception))
                self.assertIn("libusb-1.0", str(raised.exception))

    def test_system_backend_uses_the_validated_library_path(self):
        module = Mock()
        for system in ("linux", "darwin"):
            with self.subTest(system=system), patch.object(sys, "platform", system), \
                 patch.object(nuwriter, "validate_libusb_library", return_value="/system/libusb") as validate, \
                 patch.object(nuwriter.importlib, "import_module", return_value=module):
                self.assertIs(nuwriter.get_usb_backend(), module.get_backend.return_value)
                validate.assert_called_once_with()
                locator = module.get_backend.call_args.kwargs["find_library"]
                self.assertEqual(locator("usb-1.0"), "/system/libusb")


class CH341ResetTests(unittest.TestCase):
    def test_missing_adapter_returns_distinct_status_without_opening_a_port(self):
        with patch.object(ch341_reset_uart.serial.tools.list_ports, "comports", return_value=[]), \
             patch.object(ch341_reset_uart.serial, "Serial") as serial, \
             patch.object(ch341_reset_uart.sys, "argv", ["ch341_reset_uart.py", "--duration", "0.8"]), \
             patch.object(ch341_reset_uart.time, "sleep") as sleep, \
             patch.object(ch341_reset_uart.sys, "stdout", io.StringIO()) as output:
            self.assertEqual(ch341_reset_uart.main(), ch341_reset_uart.CH341_NOT_FOUND)
            self.assertIn("manual reset is required", output.getvalue())
            serial.assert_not_called()
            sleep.assert_not_called()

    def test_detected_adapter_open_error_is_not_treated_as_missing(self):
        port = SimpleNamespace(description="USB-SERIAL CH341", hwid="VID:PID=1A86:7523", device="COM17")
        with patch.object(ch341_reset_uart.serial.tools.list_ports, "comports", return_value=[port]), \
             patch.object(ch341_reset_uart.serial, "Serial", side_effect=ch341_reset_uart.serial.SerialException("Access denied")) as serial, \
             patch.object(ch341_reset_uart.sys, "argv", ["ch341_reset_uart.py", "--duration", "0.8"]), \
             patch.object(ch341_reset_uart.time, "sleep") as sleep, \
             patch.object(ch341_reset_uart.sys, "stdout", io.StringIO()) as output:
            self.assertEqual(ch341_reset_uart.main(), 1)
            self.assertIn("Access denied", output.getvalue())
            serial.assert_called_once()
            sleep.assert_not_called()


class PreAttachHookTests(unittest.TestCase):
    def test_frozen_hook_relaunches_cli_without_python_script(self):
        root = Path(nuwriter.__file__).resolve().parent
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(nuwriter.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            nuwriter.run_pre_attach_hook()
        run.assert_called_once_with([sys.executable, "--run-pre-attach-hook"], cwd=str(root), check=False)

    def test_frozen_hook_dispatch_returns_hook_status(self):
        hook_main = Mock(return_value=17)
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(runpy, "run_path", return_value={"main": hook_main}) as load, \
             patch.object(nuwriter, "discover_devices") as discover:
            self.assertEqual(nuwriter.main(["--run-pre-attach-hook"]), 17)
        load.assert_called_once_with(str(Path(nuwriter.__file__).resolve().with_name("pre-attach-hook.py")))
        hook_main.assert_called_once_with()
        discover.assert_not_called()

    def test_frozen_reset_dispatch_preserves_arguments_and_status(self):
        previous = sys.argv
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(ch341_reset_uart, "main", side_effect=lambda: (self.assertEqual(sys.argv[1:], ["--duration", "0.8"]), 3)[1]), \
             patch.object(nuwriter, "discover_devices") as discover:
            self.assertEqual(nuwriter.main(["--reset-ch341", "--duration", "0.8"]), 3)
        self.assertIs(sys.argv, previous)
        discover.assert_not_called()

    def test_frozen_reset_hook_uses_cli_and_skips_missing_adapter(self):
        module = runpy.run_path(str(PROJECT_ROOT / "pre-attach-hook.py"))
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(nuwriter.subprocess, "run", return_value=SimpleNamespace(returncode=3)) as run, \
             patch.object(nuwriter.time, "sleep") as sleep:
            self.assertEqual(module["main"](), 0)
        run.assert_called_once_with([sys.executable, "--reset-ch341", "--duration", "0.8"], check=False)
        sleep.assert_not_called()

    def test_external_hook_uses_current_python_and_script_directory(self):
        with tempfile.TemporaryDirectory(prefix="nuwriter hook ") as directory:
            root = Path(directory).resolve()
            hook = root / "pre-attach-hook.py"
            hook.write_text("raise SystemExit(0)\n", encoding="ascii")
            with patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                 patch.object(nuwriter.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
                nuwriter.run_pre_attach_hook()
            run.assert_called_once_with([sys.executable, str(hook)], cwd=str(root), check=False)

    def test_failed_external_hook_reports_its_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pre-attach-hook.py").write_text("raise SystemExit(17)\n", encoding="ascii")
            with patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                 patch.object(nuwriter.subprocess, "run", return_value=SimpleNamespace(returncode=17)):
                with self.assertRaisesRegex(nuwriter.NuWriterError, "hook failed with exit code 17"):
                    nuwriter.run_pre_attach_hook()

    def test_missing_hook_is_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(nuwriter, "__file__", str(Path(directory) / "nuwriter.py")), \
                 patch.object(nuwriter.subprocess, "run") as run:
                nuwriter.run_pre_attach_hook()
            run.assert_not_called()

    def test_reset_hook_calls_ch341_and_waits_only_after_success(self):
        hook = PROJECT_ROOT / "pre-attach-hook.py"
        module = runpy.run_path(str(hook))
        for code in (0, 17):
            with self.subTest(code=code), \
                 patch.object(nuwriter.subprocess, "run", return_value=SimpleNamespace(returncode=code)) as run, \
                 patch.object(nuwriter.time, "sleep") as sleep:
                self.assertEqual(module["main"](), code)
                run.assert_called_once()
                command = run.call_args.args[0]
                self.assertEqual(command[:3], [sys.executable, str(hook.resolve().with_name("ch341_reset_uart.py")), "--duration"])
                self.assertGreater(float(command[3]), 0)
                self.assertEqual(run.call_args.kwargs, {"check": False})
                if code == 0:
                    sleep.assert_called_once_with(1.0)
                else:
                    sleep.assert_not_called()

    def test_missing_ch341_hook_allows_manual_reset_without_waiting(self):
        module = runpy.run_path(str(PROJECT_ROOT / "pre-attach-hook.py"))
        with patch.object(nuwriter.subprocess, "run", return_value=SimpleNamespace(returncode=ch341_reset_uart.CH341_NOT_FOUND)), \
             patch.object(nuwriter.time, "sleep") as sleep, \
             patch.object(nuwriter.sys, "stdout", io.StringIO()) as output:
            self.assertEqual(module["main"](), 0)
            self.assertIn("skipping automatic reset", output.getvalue())
            self.assertIn("USB Boot mode", output.getvalue())
            sleep.assert_not_called()

    def test_manual_reset_hook_accepts_missing_adapter_from_real_subprocess(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            hook = root / "pre-attach-hook.py"
            hook.write_bytes((PROJECT_ROOT / "pre-attach-hook.py").read_bytes())
            (root / "ch341_reset_uart.py").write_text(
                "CH341_NOT_FOUND = 3\nif __name__ == '__main__':\n    raise SystemExit(CH341_NOT_FOUND)\n",
                encoding="ascii",
            )
            run_process = subprocess.run
            with patch.object(nuwriter, "__file__", str(root / "nuwriter.py")), \
                 patch.object(nuwriter.subprocess, "run", wraps=run_process) as run:
                nuwriter.run_pre_attach_hook()
            run.assert_called_once_with([sys.executable, str(hook)], cwd=str(root), check=False)

    def test_attach_runs_hook_once_before_usb_scan_for_all_targets(self):
        events = []
        devices = [SimpleNamespace(bus=1, port_numbers=(port,), address=port) for port in (2, 3)]
        config = SimpleNamespace(chip="nuc980", profile=nuwriter.NUC980_PROFILE,
                                 pack=False, initialize=True, all_devices=True, mode="SDRAM", operation="attach")
        writer = Mock()
        writer.attach.return_value = {"nand_page_size": 0, "spinand_page_size": 0, "emmc_blocks": 0}
        def discover():
            events.append("scan")
            return devices
        with patch.object(nuwriter, "config_from_arguments", return_value=config), \
             patch.object(nuwriter, "preflight", return_value=[]), \
             patch.object(nuwriter, "run_pre_attach_hook", side_effect=lambda: events.append("hook")) as hook, \
             patch.object(nuwriter, "discover_devices", side_effect=discover), \
             patch.object(nuwriter, "UsbSession", return_value=Mock()) as session_class, \
             patch.object(nuwriter, "NucWriter", return_value=writer):
            session_class.device_identity.side_effect = lambda device: (device.bus, device.port_numbers)
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-m", "-a", "NUC980DK71YC.ini"]), 0)
        self.assertEqual(events, ["hook", "scan"])
        hook.assert_called_once()
        self.assertEqual(writer.attach.call_count, 2)

    def test_failed_hook_stops_before_usb_discovery(self):
        with patch.object(nuwriter, "run_pre_attach_hook", side_effect=nuwriter.NuWriterError("hook failed")), \
             patch.object(nuwriter, "discover_devices") as discover:
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-a", "NUC980DK71YC.ini"]), 1)
            discover.assert_not_called()

    def test_offline_checks_and_existing_xusb_queries_do_not_run_hook(self):
        with patch.object(nuwriter, "run_pre_attach_hook") as hook, \
             patch.object(nuwriter, "discover_devices", return_value=[]) as discover:
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-a", "NUC980DK71YC.ini", "--check"]), 0)
            discover.assert_not_called()
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-r", "spinand", "0", "1", "unused.bin"]), 1)
            hook.assert_not_called()


class TransportTests(unittest.TestCase):
    def test_chunk_progress_updates_in_ten_percent_steps(self):
        device = Mock()
        lengths = [4096, 4096, 4096, 1]
        device.write.side_effect = lengths
        device.read.side_effect = [struct.pack("<I", length) for length in lengths]
        output = io.StringIO()
        with patch.object(nuwriter.sys, "stdout", output):
            nuwriter.UsbTransport(device).send_chunks(bytes(sum(lengths)))
        frames = [frame for frame in output.getvalue().split("\r") if "%" in frame]
        percentages = [int(frame.rsplit(None, 1)[-1].rstrip("%")) for frame in frames]
        self.assertEqual(percentages, list(range(0, 101, 10)))
        self.assertIn("Download [##########] 100%", output.getvalue())
        self.assertTrue(output.getvalue().endswith("\n"))
        self.assertEqual(device.write.call_count, len(lengths))
        self.assertEqual(device.read.call_count, len(lengths))

    def test_chunk_progress_does_not_complete_after_a_failed_ack(self):
        device = Mock()
        device.write.return_value = 4096
        device.read.side_effect = [struct.pack("<I", 4096), OSError("acknowledgement failed")]
        output = io.StringIO()
        with patch.object(nuwriter.sys, "stdout", output):
            with self.assertRaises(OSError):
                nuwriter.UsbTransport(device).send_chunks(bytes(8192))
        self.assertIn("50%", output.getvalue())
        self.assertNotIn("60%", output.getvalue())
        self.assertNotIn("100%", output.getvalue())
        self.assertTrue(output.getvalue().endswith("\n"))

    def test_trace_records_header_transfer_and_reply_without_changing_usb_calls(self):
        device = Mock()
        device.write.return_value = 56
        device.read.return_value = struct.pack("<I", 0x89)
        device.ctrl_transfer.side_effect = [0, b"\x89\x00", 0]
        transport = nuwriter.UsbTransport(device, trace=True)
        header = nuwriter.storage_header(2, kind=0, execute=1024, number=0xFFFFFFFF)
        output = io.StringIO()
        with patch.object(nuwriter.sys, "stderr", output):
            transport.set_type(9)
            transport.write(header)
            self.assertEqual(transport.read_word(), 0x89)
        text = output.getvalue()
        self.assertIn("value=0x0089", text)
        self.assertIn("index=56", text)
        self.assertIn("BULK OUT endpoint=0x02 length=56", text)
        self.assertIn(header.hex(" "), text)
        self.assertIn("BULK IN completed length=4 data=89 00 00 00", text)
        self.assertEqual(device.ctrl_transfer.call_count, 3)
        device.write.assert_called_once_with(0x02, header, timeout=10000)

    def test_trace_shows_pending_read_when_device_does_not_acknowledge(self):
        device = Mock()
        device.read.side_effect = OSError(10060, "Operation timed out")
        output = io.StringIO()
        with patch.object(nuwriter.sys, "stderr", output):
            with self.assertRaises(OSError):
                nuwriter.UsbTransport(device, trace=True).read_word(timeout=300000)
        self.assertIn("BULK IN endpoint=0x81 length=4 timeout=300000 ms", output.getvalue())
        self.assertNotIn("BULK IN completed", output.getvalue())

    def test_usb_trace_is_disabled_by_default(self):
        device = Mock()
        device.read.return_value = bytes(4)
        output = io.StringIO()
        with patch.object(nuwriter.sys, "stderr", output):
            nuwriter.UsbTransport(device).read_word()
        self.assertEqual(output.getvalue(), "")

    def test_write_uses_nuc980_endpoint_and_length_request(self):
        device = Mock()
        device.write.return_value = 3
        nuwriter.UsbTransport(device).write(b"abc")
        device.ctrl_transfer.assert_called_once_with(
            0x40, 0xA0, wValue=0x12, wIndex=3,
            data_or_wLength=b"", timeout=10000,
        )
        device.write.assert_called_once_with(0x02, b"abc", timeout=10000)

    def test_short_transfers_are_errors(self):
        device = Mock()
        device.write.return_value = 2
        transport = nuwriter.UsbTransport(device)
        with self.assertRaises(nuwriter.NuWriterError):
            transport.write(b"abc")
        device.read.return_value = b"abc"
        with self.assertRaises(nuwriter.NuWriterError):
            transport.read(4)

    def test_media_selection_uses_bidirectional_handshake(self):
        device = Mock()
        device.ctrl_transfer.side_effect = [0, struct.pack("<I", 0x87)]
        nuwriter.UsbTransport(device).set_type(7)
        self.assertEqual(device.ctrl_transfer.call_args_list[0].args, (0x40, 0xB0))
        self.assertEqual(device.ctrl_transfer.call_args_list[1].args, (0xC0, 0xB0))
        self.assertEqual(device.ctrl_transfer.call_args_list[1].kwargs["wValue"], 0x87)
        self.assertEqual(device.ctrl_transfer.call_args_list[1].kwargs["data_or_wLength"], 2)

    def test_media_selection_has_a_deadline(self):
        device = Mock()
        device.ctrl_transfer.side_effect = [0, bytes(4)]
        with patch.object(nuwriter.time, "monotonic", side_effect=[0, 11]):
            with self.assertRaisesRegex(nuwriter.NuWriterError, "Timed out"):
                nuwriter.UsbTransport(device).set_type(7)

    def test_media_selection_accepts_short_ack_like_c(self):
        for reply in (b"\x8a", b"\x8a\x00", b"\x8a\x00\x00", b"\x8a\xff\xff\xff"):
            with self.subTest(reply=reply):
                device = Mock()
                device.ctrl_transfer.side_effect = [0, reply]
                nuwriter.UsbTransport(device).set_type(10)
                self.assertEqual(device.ctrl_transfer.call_count, 2)

    def test_wrong_or_empty_ack_reports_last_reply(self):
        for reply in (b"", b"\x8b", bytes(4)):
            with self.subTest(reply=reply):
                device = Mock()
                device.ctrl_transfer.side_effect = [0, reply]
                with patch.object(nuwriter.time, "monotonic", side_effect=[0, 11]):
                    with self.assertRaises(nuwriter.NuWriterError) as raised:
                        nuwriter.UsbTransport(device).set_type(10)
                self.assertIn("wValue=0x008a", str(raised.exception))
                expected = reply.hex(" ") if reply else "<empty>"
                self.assertIn(f"last reply={expected}", str(raised.exception))

    def test_chunks_use_little_endian_length_ack(self):
        device = Mock()
        device.write.side_effect = [4096, 1]
        device.read.side_effect = [struct.pack("<I", 4096), struct.pack("<I", 1)]
        nuwriter.UsbTransport(device).send_chunks(bytes(4097))
        self.assertEqual(device.write.call_args_list[1].args, (0x02, bytes(1)))


class TransferProgressTests(unittest.TestCase):
    def assert_progress(self, output, label):
        frames = [frame for frame in output.getvalue().split("\r") if label in frame]
        percentages = [int(frame.rsplit(None, 1)[-1].rstrip("%")) for frame in frames]
        self.assertEqual(percentages, list(range(0, 101, 10)))
        self.assertTrue(output.getvalue().endswith("\n"))

    def test_sdram_progress_for_tiny_full_partial_and_multiple_chunks(self):
        for length in (1, 4096, 4097, 40961):
            with self.subTest(length=length):
                transport = Mock()
                transport.read_word.return_value = 0x80
                output = io.StringIO()
                with patch.object(nuwriter.sys, "stdout", output):
                    writer = nuwriter.Nuc980Writer(fixture_config(), transport)
                    writer.download(bytes(length), 0x8000, True, 0)
                self.assert_progress(output, "SDRAM download 0x00008000")
                self.assertEqual(transport.expect.call_count, (length + 4095) // 4096)
                self.assertEqual(transport.write.call_args_list[-1].args, (bytes((length - 1) % 4096 + 1),))

    def test_each_sdram_download_starts_a_new_progress_bar(self):
        transport = Mock()
        transport.read_word.return_value = 0x80
        output = io.StringIO()
        with patch.object(nuwriter.sys, "stdout", output):
            writer = nuwriter.Nuc980Writer(fixture_config(), transport)
            writer.download(b"dtb", 0x1400000, False, 0)
            writer.download(b"kernel", 0x8000, True, 0x81400000)
        self.assert_progress(output, "SDRAM download 0x01400000")
        self.assert_progress(output, "SDRAM download 0x00008000")

    def test_program_progress_waits_for_completion_for_each_media_and_image_kind(self):
        for mode in ("NAND", "SPINAND", "SPINOR", "SD"):
            for kind in (0, 2):
                with self.subTest(mode=mode, kind=kind):
                    config = fixture_config()
                    config.mode = mode
                    output = io.StringIO()
                    snapshots = []
                    transport = Mock()
                    def acknowledge():
                        snapshots.append(output.getvalue())
                        return 100
                    transport.read_word.side_effect = acknowledge
                    data = bytes(65537)
                    prepared = nuwriter.PreparedImage(nuwriter.Image(Path("image.bin"), kind, 0x200, 0), data, len(data))
                    with patch.object(nuwriter.sys, "stdout", output):
                        nuwriter.Nuc980Writer(config, transport).program(prepared)
                    self.assert_progress(output, f"{mode} program")
                    self.assertTrue(all("100%" not in text for text in snapshots))
                    self.assertEqual(transport.expect.call_count, 17)

    def test_pack_progress_covers_all_children_without_restarting(self):
        first = struct.pack("<4I", 65536, 0, 0, 0xFFFFFFFF) + bytes(65536)
        second = struct.pack("<4I", 4097, 0x20000, 0, 0xFFFFFFFF) + bytes(4097)
        data = struct.pack("<4I", 5, 65536 + 4097, 2, 0xFFFFFFFF) + first + second
        prepared = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))
        for mode in ("NAND", "SPINAND", "SPINOR", "SD"):
            with self.subTest(mode=mode):
                config = fixture_config()
                config.mode = mode
                transport = Mock()
                output = io.StringIO()
                snapshots = []
                def acknowledge():
                    snapshots.append(output.getvalue())
                    return 100
                transport.read_word.side_effect = acknowledge
                with patch.object(nuwriter.sys, "stdout", output):
                    nuwriter.Nuc980Writer(config, transport).program_pack(prepared)
                self.assert_progress(output, f"{mode} pack program")
                self.assertTrue(all("100%" not in text for text in snapshots))
                self.assertEqual(transport.write.call_count, 22)

    def test_progress_does_not_complete_after_transfer_or_final_status_errors(self):
        data = b"payload"
        single = nuwriter.PreparedImage(nuwriter.Image(Path("image.bin"), 0, 0, 0), data, len(data))
        pack = struct.pack("<4I", 5, len(data), 1, 0xFFFFFFFF) + struct.pack("<4I", len(data), 0, 0, 0xFFFFFFFF) + data
        packed = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), pack, len(pack))
        for operation in ("download", "program", "program_pack"):
            with self.subTest(operation=operation):
                transport = Mock()
                if operation == "download":
                    transport.read_word.return_value = 0x80
                    transport.expect.side_effect = OSError("data acknowledgement failed")
                else:
                    replies = [0] if operation == "program" else [0, 0, 0, len(data)]
                    transport.read_word.side_effect = replies + [OSError("completion failed")]
                output = io.StringIO()
                writer = nuwriter.Nuc980Writer(fixture_config(), transport)
                with patch.object(nuwriter.sys, "stdout", output):
                    with self.assertRaises((OSError, nuwriter.NuWriterError)):
                        if operation == "download":
                            writer.download(data, 0x8000, False, 0)
                        elif operation == "program":
                            writer.program(single)
                        else:
                            writer.program_pack(packed)
                self.assertNotIn("100%", output.getvalue())
                self.assertTrue(output.getvalue().endswith("\n"))

    def test_program_verify_progress_does_not_complete_after_verification_failure(self):
        config = fixture_config()
        config.operation = "program_verify"
        transport = Mock()
        prepared = nuwriter.PreparedImage(nuwriter.Image(Path("image.bin"), 0, 0, 0), b"data", 4)
        writer = nuwriter.Nuc980Writer(config, transport)
        output = io.StringIO()
        with patch.object(nuwriter.sys, "stdout", output), \
             patch.object(writer, "verify_data", side_effect=nuwriter.NuWriterError("Verification failed")):
            with self.assertRaisesRegex(nuwriter.NuWriterError, "Verification failed"):
                writer.program(prepared)
        self.assertIn("90%", output.getvalue())
        self.assertNotIn("100%", output.getvalue())


class InitializationTests(unittest.TestCase):
    def test_default_resources_use_sibling_sys_cfg_and_xusb(self):
        config = fixture_config()
        root = Path(nuwriter.__file__).resolve().parent
        self.assertEqual(config.resource_dir, root)
        self.assertEqual(config.ddr().parent, root / "sys_cfg" / "nuc980")
        self.assertEqual(config.xusb("xusb64.bin"), root / "xusb" / "nuc980" / "xusb64.bin")

    def test_custom_resource_root_changes_both_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = fixture_config(resource_dir=root)
            self.assertEqual(config.ddr().parent, root / "sys_cfg" / "nuc980")
            self.assertEqual(config.xusb("xusb128.bin"), root / "xusb" / "nuc980" / "xusb128.bin")

    def test_info_layout_matches_c_alignment(self):
        config = fixture_config()
        data = config.user_info()
        self.assertEqual(len(data), 84)
        self.assertEqual(struct.unpack_from("<H", data, 60)[0], 2048)
        self.assertEqual(struct.unpack_from("<I", data, 72)[0], 1024)
        self.assertEqual(data[80], 0)

    def test_ddr_preserves_duplicate_delay_entries(self):
        config = fixture_config()
        data, name = nuwriter.load_ddr(config.ddr())
        self.assertEqual(name, "xusb64.bin")
        self.assertNotIn(struct.pack("<I", 0xB0000000), data)
        self.assertGreater(data.count(struct.pack("<II", 0x55AA55AA, 1)), 1)

    def test_reserved_size_accepts_existing_trailing_semicolon(self):
        config = fixture_config()
        self.assertEqual(config.number("SD", "reserved_size"), 1024)

    def test_attach_downloads_xusb_without_its_file_header(self):
        config = fixture_config()
        transport = Mock()
        transport.read_word.return_value = 8
        transport.read.return_value = bytes(84)
        image = struct.pack("<4I", 0xA55A4257, 0x8000, 3, 1) + b"usb"
        with patch.object(nuwriter, "load_ddr", return_value=(bytes(8), "xusb.bin")):
            with patch.object(Path, "read_bytes", autospec=True, return_value=image) as read_image:
                nuwriter.Nuc980Writer(config, transport).attach()
        read_image.assert_called_once_with(config.resource_dir / "xusb" / "nuc980" / "xusb.bin")
        self.assertEqual(transport.write.call_args_list[0].args, (struct.pack("<II", 8, 16),))
        self.assertEqual(transport.write.call_args_list[2].args, (struct.pack("<II", 3, 0x8000),))
        transport.send_chunks.assert_called_once_with(b"usb")
        transport.set_type.assert_called_once_with(10)

    def test_attach_skips_download_if_xusb_is_already_running(self):
        config = fixture_config()
        transport = Mock()
        transport.read_word.return_value = 4097
        transport.read.return_value = bytes(84)
        with patch.object(nuwriter, "load_ddr", return_value=(bytes(8), "xusb.bin")):
            nuwriter.Nuc980Writer(config, transport).attach()
        transport.send_chunks.assert_not_called()
        transport.expect.assert_called_once_with(0x90)

    def test_windows_nand_info_normalizes_last_block_indexes(self):
        config = fixture_config()
        config.mode = "NAND"
        for last_index in (1023, 2047, 4095, 8191):
            with self.subTest(last_index=last_index):
                values = dict.fromkeys(nuwriter.INFO_FIELDS, 0)
                values["nand_block_count"] = last_index
                transport = Mock()
                transport.read.return_value = nuwriter.INFO_STRUCT.pack(*(values[key] for key in nuwriter.INFO_FIELDS))
                info = nuwriter.Nuc980Writer(config, transport).get_info()
                self.assertEqual(info["nand_block_count"], last_index + 1)

    def test_windows_nand_user_geometry_overrides_auto_information(self):
        config = fixture_config()
        config.mode = "NAND"
        config.ini.set("NAND", "using_user_defined", "yes")
        config.ini.set("NAND", "blockperflash", "512")
        config.ini.set("NAND", "pageperblock", "32")
        transport = Mock()
        transport.read.return_value = bytes(84)
        info = nuwriter.Nuc980Writer(config, transport).get_info()
        self.assertEqual((info["nand_block_count"], info["nand_page_per_block"]), (512, 32))


class FlashTests(unittest.TestCase):
    def config(self):
        return fixture_config()

    def test_nand_header_is_56_bytes(self):
        header = nuwriter.storage_header(0, 12, 2, 0x200, 0x1000, 16)
        self.assertEqual(len(header), 56)
        self.assertEqual(struct.unpack_from("<4I", header, 28), (2, 0x200, 0x1000, 0))
        self.assertEqual(struct.unpack_from("<I", header, 52)[0], 16)

    def test_environment_crc_and_line_endings(self):
        data = nuwriter.environment_image(b"foo=bar\r\nsecond=value", 0x10000)
        self.assertEqual(len(data), 0x10000)
        self.assertEqual(data[4:26], b"foo=bar\x00second=value\x00\x00")
        self.assertEqual(struct.unpack_from("<I", data)[0], nuwriter.zlib.crc32(data[4:]))
        with self.assertRaises(nuwriter.NuWriterError):
            nuwriter.environment_image(b"toolong", 8)

    def test_spinand_environment_is_128_kib(self):
        image = nuwriter.Image(Path("env.txt"), 1, 0, 0x80000)
        with patch.object(Path, "read_bytes", return_value=b"foo=bar\n"):
            prepared = nuwriter.prepare_image(self.config(), image)
        self.assertEqual(len(prepared.data), 0x20000)

    def test_loader_keeps_original_file_length_in_request(self):
        transport = Mock()
        config = self.config()
        image = nuwriter.Image(Path("loader.bin"), 2, 0x200, 0x1000)
        with patch.object(Path, "read_bytes", return_value=b"loader"):
            prepared = nuwriter.prepare_image(config, image)
        nuwriter.Nuc980Writer(config, transport).program(prepared)
        header = transport.write.call_args_list[0].args[0]
        self.assertEqual(struct.unpack_from("<I", header, 4)[0], 6)
        self.assertEqual(struct.unpack_from("<I", header, 8)[0], 1)
        self.assertEqual(struct.unpack_from("<I", header, 36)[0], 0x1000)
        self.assertEqual(prepared.data[prepared.init_size:], b"loader")
        self.assertEqual(prepared.init_size % 16, 0)

    def test_verify_mismatch_sends_failure_ack_and_raises(self):
        transport = Mock()
        transport.read.return_value = b"bad" + bytes(4093)
        writer = nuwriter.Nuc980Writer(self.config(), transport)
        with self.assertRaisesRegex(nuwriter.NuWriterError, "Verification failed"):
            writer.verify_data(b"good")
        transport.write.assert_called_once_with(bytes(4))

    def test_verify_final_packet_is_padded_to_4096(self):
        transport = Mock()
        transport.read.return_value = b"ok" + bytes(4094)
        nuwriter.Nuc980Writer(self.config(), transport).verify_data(b"ok")
        transport.read.assert_called_once_with(4096, minimum=2)
        transport.write.assert_called_once_with(struct.pack("<I", 4096))


class MediaTests(unittest.TestCase):
    def config(self, mode, operation="program"):
        config = fixture_config()
        config.mode, config.operation = mode, operation
        return config

    def test_mmc_header_matches_c_100_byte_layout(self):
        header = nuwriter.mmc_header(6, reserved=2048, partition_count=2, sizes=(10, 20, 0, 0))
        self.assertEqual(len(header), 100)
        self.assertEqual(struct.unpack_from("<I", header, 44)[0], 2048)
        self.assertEqual(struct.unpack_from("<9I", header, 64), (2, 10, 20, 0, 0, 0, 0, 0, 0))

    def test_spinor_consumes_extra_status_at_64_kib_boundary(self):
        transport = Mock()
        image = nuwriter.Image(Path("data.bin"), 0, 0, 0)
        prepared = nuwriter.PreparedImage(image, bytes(0x10000), 0x10000)
        nuwriter.Nuc980Writer(self.config("SPINOR"), transport).program(prepared)
        self.assertEqual(transport.expect.call_count, 16)
        self.assertEqual(transport.read_word.call_count, 2)

    def test_sd_loader_padding_is_not_verified(self):
        config = self.config("SD", "program_verify")
        image = nuwriter.Image(Path("loader.bin"), 2, 0x200, 0x400)
        with patch.object(Path, "read_bytes", return_value=b"loader"):
            prepared = nuwriter.prepare_image(config, image)
        self.assertEqual(prepared.data[-32:], b"\xff" * 32)
        transport = Mock()
        transport.read.return_value = b"loader" + bytes(4090)
        nuwriter.Nuc980Writer(config, transport).program(prepared)
        header = transport.write.call_args_list[0].args[0]
        self.assertEqual(struct.unpack_from("<I", header, 8)[0], 1)
        self.assertEqual(struct.unpack_from("<I", header, 36)[0], 0x400)
        transport.read.assert_called_once_with(4096, minimum=6)

    def test_windows_image_headers_keep_configured_execution_address_and_offset(self):
        for mode in ("NAND", "SPINAND", "SPINOR", "SD"):
            for kind in (0, 1, 2):
                with self.subTest(mode=mode, kind=kind):
                    transport = Mock()
                    image = nuwriter.Image(Path("image.bin"), kind, 0x8000, 0x40000)
                    prepared = nuwriter.PreparedImage(image, b"abc", 3)
                    writer = nuwriter.Nuc980Writer(self.config(mode), transport)
                    writer.wait_progress = Mock()
                    writer.program(prepared)
                    header = transport.write.call_args_list[0].args[0]
                    self.assertEqual(struct.unpack_from("<I", header, 8)[0], 1 if kind == 2 else 0)
                    self.assertEqual(struct.unpack_from("<I", header, 32)[0], 0x8000)
                    self.assertEqual(struct.unpack_from("<I", header, 36)[0], 0x40000)

    def test_sd_read_uses_sectors_and_trims_final_packet(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self.config("SD", "read")
            path = Path(directory) / "read.bin"
            config.ini.set("SD", "read_path", str(path))
            config.ini.set("SD", "read_start_blocks", "2")
            config.ini.set("SD", "read_offset_blocks", "1")
            transport = Mock()
            transport.read.return_value = b"a" * 4096
            nuwriter.Nuc980Writer(config, transport).read_flash()
            self.assertEqual(path.read_bytes(), b"a" * 512)
            header = transport.write.call_args_list[0].args[0]
            self.assertEqual(struct.unpack_from("<I", header, 4)[0], 512)
            self.assertEqual(struct.unpack_from("<I", header, 36)[0], 1024)

    def test_spinand_erase_consumes_block_count_and_final_index(self):
        transport = Mock()
        transport.read_word.side_effect = [0x89, 3, 0, 1, 2]
        writer = nuwriter.Nuc980Writer(self.config("SPINAND", "erase"), transport)
        writer.info = {"spinand_block_count": 3}
        writer.erase()
        self.assertEqual(transport.read_word.call_count, 5)

    def test_device_progress_errors_are_not_success(self):
        transport = Mock()
        transport.read_word.return_value = 0x10064
        with self.assertRaises(nuwriter.NuWriterError):
            nuwriter.Nuc980Writer(self.config("NAND"), transport).wait_progress()

    def test_device_progress_has_whole_operation_timeout(self):
        transport = Mock()
        writer = nuwriter.Nuc980Writer(self.config("NAND"), transport, operation_timeout=1000)
        with patch.object(nuwriter.time, "monotonic", side_effect=[0, 2]):
            with self.assertRaisesRegex(nuwriter.NuWriterError, "Timed out"):
                writer.wait_progress()

    def test_windows_sdram_execute_reads_final_partial_ack(self):
        transport = Mock()
        transport.read_word.return_value = 0x80
        writer = nuwriter.Nuc980Writer(self.config("SDRAM"), transport)
        writer.download(b"abc", 0x8000, True, 0)
        transport.expect.assert_called_once_with(3)
        header = transport.write.call_args_list[0].args[0]
        self.assertEqual(struct.unpack("<4I", header), (0, 3, 0x80008000, 0))

    def test_sdram_download_only_reads_final_ack(self):
        transport = Mock()
        transport.read_word.return_value = 0x80
        nuwriter.Nuc980Writer(self.config("SDRAM"), transport).download(b"abc", 0x8000, False, 0)
        transport.expect.assert_called_once_with(3)

    def test_sd_format_rejects_overcommitted_partitions(self):
        config = self.config("SD", "format")
        transport = Mock()
        writer = nuwriter.Nuc980Writer(config, transport)
        writer.info = {"emmc_blocks": 2048 * 1024}
        with self.assertRaises(nuwriter.NuWriterError):
            writer.format_sd()
        transport.write.assert_not_called()

    def test_flash_read_units_match_each_media(self):
        for mode, block_size, expected_offset in (("NAND", 4096, 2),
                                                   ("SPINAND", 4096, 2),
                                                   ("SPINOR", 0x10000, 0x20000)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                config = self.config(mode, "read")
                path = Path(directory) / "read.bin"
                config.ini.set(mode, "read_path", str(path))
                config.ini.set(mode, "read_start_blocks", "2")
                config.ini.set(mode, "read_offset_blocks", "1")
                transport = Mock()
                transport.read.return_value = bytes(4096)
                writer = nuwriter.Nuc980Writer(config, transport)
                writer.info = {"nand_page_size": 2048, "nand_page_per_block": 2,
                               "spinand_page_size": 2048, "spinand_page_per_block": 2}
                writer.read_flash()
                header = transport.write.call_args_list[0].args[0]
                self.assertEqual(struct.unpack_from("<I", header, 4)[0], block_size)
                self.assertEqual(struct.unpack_from("<I", header, 36)[0], expected_offset)
                self.assertEqual(path.stat().st_size, block_size)

    def test_sd_format_assigns_remaining_capacity_to_last_partition(self):
        config = self.config("SD", "format")
        transport = Mock()
        transport.read_word.side_effect = [0, 100]
        writer = nuwriter.Nuc980Writer(config, transport)
        writer.info = {"emmc_blocks": 2048 * 8192}
        writer.format_sd()
        header = transport.write.call_args.args[0]
        self.assertEqual(struct.unpack_from("<I", header, 44)[0], 1024 * 2048)
        self.assertEqual(struct.unpack_from("<5I", header, 64), (3, 1024, 1024, 5120, 0))

    def test_sdram_execute_reads_ack_for_a_full_final_packet(self):
        transport = Mock()
        transport.read_word.return_value = 0x80
        nuwriter.Nuc980Writer(self.config("SDRAM"), transport).download(bytes(4096), 0x8000, True, 0)
        transport.expect.assert_called_once_with(4096)

    def test_windows_read_tail_sizes_depend_on_media(self):
        for mode, read_size in (("NAND", 2048), ("SPINAND", 4096), ("SD", 4096)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                config = self.config(mode, "read")
                config.ini.set(mode, "read_path", str(Path(directory) / "read.bin"))
                config.ini.set(mode, "read_start_blocks", "0")
                config.ini.set(mode, "read_offset_blocks", "1")
                transport = Mock()
                transport.read.return_value = bytes(read_size)
                writer = nuwriter.Nuc980Writer(config, transport)
                writer.info = {"nand_page_size": 2048, "nand_page_per_block": 1,
                               "spinand_page_size": 2048, "spinand_page_per_block": 1}
                writer.read_flash()
                payload = 512 if mode == "SD" else 2048
                transport.read.assert_called_once_with(read_size, minimum=payload)
                self.assertEqual((Path(directory) / "read.bin").stat().st_size, payload)

    def test_windows_spinand_read_uses_distinct_nonzero_block_indexes(self):
        for block in (1, 4, 8, 64, 512, 1023):
            with self.subTest(block=block), tempfile.TemporaryDirectory() as directory:
                config = self.config("SPINAND", "read")
                config.byte_range = (block * 0x20000, 2048)
                config.ini.set("SPINAND", "read_path", str(Path(directory) / "read.bin"))
                transport = Mock()
                transport.read.return_value = bytes(4096)
                writer = nuwriter.Nuc980Writer(config, transport)
                writer.info = {"spinand_page_size": 2048, "spinand_page_per_block": 64}
                writer.read_flash()
                header = transport.write.call_args_list[0].args[0]
                self.assertEqual(struct.unpack_from("<I", header, 36)[0], block)
                self.assertEqual(struct.unpack_from("<I", header, 4)[0], 2048)

    def test_windows_dtb_parameter_is_set_only_when_running(self):
        for execute in (False, True):
            with self.subTest(execute=execute):
                writer = nuwriter.Nuc980Writer(self.config("SDRAM"), Mock())
                writer.download = Mock()
                writer.download_sdram((b"kernel", 0x8000, execute, b"dtb", 0x100000))
                self.assertEqual(writer.download.call_args_list[0].args, (b"dtb", 0x100000, False, 0))
                self.assertEqual(writer.download.call_args_list[1].args,
                                 (b"kernel", 0x8000, execute, 0x80100000 if execute else 0))

    def test_windows_nand_erase_all_preserves_bad_block_markers(self):
        transport = Mock()
        transport.read_word.side_effect = [0, 100]
        writer = nuwriter.Nuc980Writer(self.config("NAND", "erase"), transport)
        writer.info = {"nand_block_count": 1024}
        writer.erase()
        header = transport.write.call_args.args[0]
        self.assertEqual(struct.unpack_from("<I", header, 8)[0], 0xFFFFFFFF)
        self.assertEqual(struct.unpack_from("<3I", header, 28), (0, 1024, 0))


class SdramDiagnosticTests(unittest.TestCase):
    def writer(self, transport):
        config = fixture_config()
        config.mode = "SDRAM"
        return nuwriter.Nuc980Writer(config, transport)

    def test_dtb_cleanup_finishes_before_the_kernel_media_selection(self):
        transport = Mock()
        state = {"elapsed": 0.0, "cleanup_at": None, "headers": 0, "selected_before_cleanup": False}

        def select(media):
            self.assertEqual(media, nuwriter.MEDIA["SDRAM"])
            cleanup_at = state["cleanup_at"]
            if cleanup_at is not None:
                state["selected_before_cleanup"] = state["elapsed"] < cleanup_at

        def write(data):
            if len(data) == 16:
                state["headers"] += 1

        def read_word():
            if state["headers"] == 2 and state["selected_before_cleanup"]:
                raise OSError(10060, "Firmware cleanup discarded the next SDRAM selection")
            return 0x80

        def expect(size):
            if state["headers"] == 1:
                state["cleanup_at"] = state["elapsed"] + 0.003

        def settle(seconds):
            state["elapsed"] += seconds

        transport.set_type.side_effect = select
        transport.write.side_effect = write
        transport.read_word.side_effect = read_word
        transport.expect.side_effect = expect
        with patch.object(nuwriter.time, "sleep", side_effect=settle):
            self.writer(transport).download_sdram((b"kernel", 0x8000, True, b"dtb", 0x1400000))
        self.assertFalse(state["selected_before_cleanup"])
        self.assertEqual(state["headers"], 2)
        self.assertEqual(transport.expect.call_args_list, [unittest.mock.call(3), unittest.mock.call(6)])

    def test_failed_dtb_does_not_wait_or_send_the_kernel(self):
        writer = self.writer(Mock())
        writer.download = Mock(side_effect=nuwriter.NuWriterError("DTB transfer failed"))
        with patch.object(nuwriter.time, "sleep") as settle:
            with self.assertRaisesRegex(nuwriter.NuWriterError, "DTB transfer failed"):
                writer.download_sdram((b"kernel", 0x8000, True, b"dtb", 0x1400000))
        writer.download.assert_called_once_with(b"dtb", 0x1400000, False, 0)
        settle.assert_not_called()

    def test_download_without_dtb_has_no_inter_transfer_wait(self):
        writer = self.writer(Mock())
        writer.download = Mock()
        with patch.object(nuwriter.time, "sleep") as settle:
            writer.download_sdram((b"kernel", 0x8000, True, b"", 0))
        writer.download.assert_called_once_with(b"kernel", 0x8000, True, 0)
        settle.assert_not_called()

    def test_sdram_wrong_header_ack_stops_before_payload(self):
        transport = Mock()
        transport.read_word.return_value = 0x90
        with self.assertRaisesRegex(nuwriter.NuWriterError, "header acknowledgement.*Unexpected SDRAM ACK"):
            self.writer(transport).download(b"data", 0x1400000, False, 0)
        self.assertEqual(transport.write.call_count, 1)

    def test_sdram_timeouts_identify_each_transfer_stage(self):
        for stage in ("media selection", "16-byte header transmission", "header acknowledgement",
                      "data transmission", "data acknowledgement"):
            with self.subTest(stage=stage):
                transport = Mock()
                transport.read_word.return_value = 0x80
                error = OSError(10060, "Operation timed out")
                if stage == "media selection":
                    transport.set_type.side_effect = error
                elif stage == "16-byte header transmission":
                    transport.write.side_effect = error
                elif stage == "header acknowledgement":
                    transport.read_word.side_effect = error
                elif stage == "data transmission":
                    transport.write.side_effect = [None, error]
                else:
                    transport.expect.side_effect = error
                with self.assertRaises(nuwriter.NuWriterError) as raised:
                    self.writer(transport).download(b"data", 0x1400000, False, 0)
                self.assertIn("0x01400000", str(raised.exception))
                self.assertIn(stage, str(raised.exception))
                self.assertIn("10060", str(raised.exception))


class PackTests(unittest.TestCase):
    def config(self, mode="SPINAND"):
        config = fixture_config()
        config.mode = mode
        return config

    def test_pack_data_and_loader_match_legacy_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.bin"
            source.write_bytes(b"abc")
            config = self.config()
            images = [nuwriter.Image(source, kind, 0x200, 0x1000) for kind in (0, 2)]
            prepared = [nuwriter.prepare_image(config, image) for image in images]
            data = nuwriter.build_pack(config, prepared)
            self.assertEqual(struct.unpack_from("<4I", data), (5, 0x10000, 2, 0xFFFFFFFF))
            children = nuwriter.parse_pack(data)
            self.assertEqual(children[0][1], b"abc")
            loader = children[1][1]
            self.assertEqual(loader[:16], struct.pack("<4sIII", b" TVN", 0x200, 3, 0xFFFFFFFF))
            self.assertEqual(struct.unpack_from("<HH5B", loader, 16), (2048, 64, 0x6B, 0xFF, 0xFF, 0xFF, 1))
            self.assertEqual(loader[32:36], b"\x55\xaa\x55\xaa")
            self.assertEqual(loader[-3:], b"abc")

    def test_sd_pack_includes_48_byte_partition_record(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data.bin"
            path.write_bytes(b"a")
            config = self.config("SD")
            image = nuwriter.Image(path, 0, 0, 0x1000)
            data = nuwriter.build_pack(config, [nuwriter.prepare_image(config, image)])
            children = nuwriter.parse_pack(data)
            self.assertEqual(len(children), 2)
            self.assertEqual(children[1][2], 3)
            self.assertEqual(len(children[1][1]), 48)
            self.assertEqual(struct.unpack_from("<4I", children[1][1]), (0, 3, 1024, 0xFFFFFFFF))
            self.assertEqual(struct.unpack_from("<I", data, 4)[0], 0x10000)

    def test_truncated_and_trailing_pack_data_are_rejected(self):
        data = struct.pack("<4I", 5, 1, 1, 0xFFFFFFFF) + struct.pack("<4I", 1, 0, 0, 0xFFFFFFFF) + b"a"
        self.assertEqual(len(nuwriter.parse_pack(data)), 1)
        for invalid in (data[:-1], data + b"a", bytes(16)):
            with self.assertRaises(nuwriter.NuWriterError):
                nuwriter.parse_pack(invalid)

    def test_invalid_pack_verify_is_rejected_before_usb_writes(self):
        config = self.config()
        config.operation = "program_verify"
        transport = Mock()
        image = nuwriter.Image(Path("pack.bin"), 3, 0, 0)
        prepared = nuwriter.PreparedImage(image, bytes(16), 16)
        with self.assertRaisesRegex(nuwriter.NuWriterError, "Invalid NUC980 pack header"):
            nuwriter.Nuc980Writer(config, transport).program_pack(prepared)
        transport.write.assert_not_called()

    def test_pack_program_verify_runs_burn_then_verify(self):
        config = self.config("SPINAND")
        config.operation = "program_verify"
        config.ini.remove_section("DDR")
        config.compatible = False
        data = struct.pack("<4I", 5, 0x10000, 1, 0xFFFFFFFF) + struct.pack("<4I", 3, 0, 0, 0xFFFFFFFF) + b"abc"
        prepared = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))
        transport = Mock()
        transport.timeout = 10000
        transport.read.return_value = b"abc".ljust(4096, b"\xff")
        with patch.object(nuwriter.sys, "stdout", io.StringIO()):
            nuwriter.Nuc980Writer(config, transport).run([prepared])
        headers = [call.args[0] for call in transport.write.call_args_list if len(call.args[0]) == 56]
        self.assertEqual([struct.unpack_from("<I", header)[0] for header in headers], [5, 7])
        self.assertEqual(transport.read.call_count, 1)
        self.assertEqual(transport.read.call_args.args, (4096,))

    def test_pack_verify_cli_accepts_valid_pack_in_offline_check(self):
        with tempfile.TemporaryDirectory() as directory:
            pack = Path(directory) / "pack.bin"
            pack.write_bytes(struct.pack("<4I", 5, 0x10000, 1, 0xFFFFFFFF) +
                             struct.pack("<4I", 3, 0, 0, 0xFFFFFFFF) + b"abc")
            with patch.object(nuwriter, "discover_devices") as discover, \
                 patch.object(nuwriter, "run_pre_attach_hook") as hook, \
                 patch.object(nuwriter.sys, "stdout", io.StringIO()):
                self.assertEqual(nuwriter.main(["--chip", "nuc980", "-w", "spinand", str(pack), "-o", "verify", "--check"]), 0)
                discover.assert_not_called()
                hook.assert_not_called()

    def test_nand_pack_has_child_header_and_completion_ack(self):
        config = self.config("NAND")
        data = struct.pack("<4I", 5, 3, 1, 0xFFFFFFFF) + struct.pack("<4I", 3, 0, 0, 0xFFFFFFFF) + b"abc"
        transport = Mock()
        prepared = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))
        nuwriter.Nuc980Writer(config, transport).program_pack(prepared)
        self.assertEqual(transport.read_word.call_count, 5)
        self.assertEqual(transport.write.call_args_list[-1].args, (b"abc",))

    def test_windows_spinand_pack_consumes_each_child_header_and_completion(self):
        config = self.config("SPINAND")
        first = struct.pack("<4I", 3, 0, 0, 0xFFFFFFFF) + b"abc"
        second = struct.pack("<4I", 2, 0x20000, 0, 0xFFFFFFFF) + b"de"
        data = struct.pack("<4I", 5, 5, 2, 0xFFFFFFFF) + first + second
        transport = Mock()
        prepared = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))
        nuwriter.Nuc980Writer(config, transport).program_pack(prepared)
        self.assertEqual(transport.read_word.call_count, 8)
        operations = [entry[0] for entry in transport.method_calls if entry[0] != "set_type"]
        self.assertEqual(operations, ["write", "read_word", "write", "read_word",
                                     "write", "read_word", "write", "read_word", "read_word",
                                     "write", "read_word", "write", "read_word", "read_word"])
        self.assertEqual(transport.write.call_args_list[-1].args, (b"de",))

    def test_windows_spinor_pack_reads_completion_for_a_4096_byte_tail(self):
        config = self.config("SPINOR")
        data = struct.pack("<4I", 5, 4096, 1, 0xFFFFFFFF) + struct.pack("<4I", 4096, 0, 0, 0xFFFFFFFF) + bytes(4096)
        transport = Mock()
        transport.read_word.side_effect = [0x87, 0, 4096, 100]
        prepared = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))
        nuwriter.Nuc980Writer(config, transport).program_pack(prepared)
        self.assertEqual(transport.read_word.call_count, 4)

    def test_windows_pack_loader_ddr_is_checked_before_programming(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "loader.bin"
            source.write_bytes(b"loader")
            config = self.config()
            config.ini.set("DDR", "ddr", "NUC980DK71YC.ini")
            prepared = nuwriter.prepare_image(config, nuwriter.Image(source, 2, 0x200, 0))
            data = nuwriter.build_pack(config, [prepared])
            self.assertEqual(len(nuwriter.validate_pack(config, data)), 1)
            config.ini.set("DDR", "ddr", "NUC980DF61YC.ini")
            transport = Mock()
            image = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))
            with self.assertRaisesRegex(nuwriter.NuWriterError, "DDR data does not match"):
                nuwriter.Nuc980Writer(config, transport).program_pack(image)
            transport.write.assert_not_called()

    def test_windows_pack_rejects_truncated_loader_ddr(self):
        payload = b" TVN" + bytes(28) + struct.pack("<II", 0xAA55AA55, 100)
        data = struct.pack("<4I", 5, len(payload), 1, 0xFFFFFFFF) + struct.pack("<4I", len(payload), 0, 2, 0xFFFFFFFF) + payload
        with self.assertRaisesRegex(nuwriter.NuWriterError, "truncated loader DDR"):
            nuwriter.validate_pack(self.config(), data)


class IntegratedPackTests(unittest.TestCase):
    def test_cli_json_generates_data_environment_and_partition_for_all_media(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, env = root / "data.bin", root / "env.txt"
            source.write_bytes(b"data")
            env.write_bytes(b"key=value\n")
            for media in ("spinand", "spinor", "nand", "sd", "emmc"):
                with self.subTest(media=media):
                    output, config = root / (media + ".bin"), root / (media + ".json")
                    images = [{"file": str(source), "offset": "0x100000", "type": 3},
                              {"file": str(env), "offset": "0x80000", "type": "env"}]
                    if media in {"sd", "emmc"}:
                        images.append({"type": "partition", "partition": {"count": 1, "reserved_size": 32, "sizes": [0]}})
                    config.write_text(nuwriter.json.dumps({"mode": media, "output": str(output), "image": images}), encoding="utf-8")
                    with patch.object(nuwriter, "run_pre_attach_hook") as hook, patch.object(nuwriter, "discover_devices") as discover:
                        self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(config), "--check"]), 0)
                        self.assertFalse(output.exists())
                        self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(config)]), 0)
                        hook.assert_not_called()
                        discover.assert_not_called()
                    self.assertEqual([child[2] for child in nuwriter.parse_pack(output.read_bytes())], [0, 1, 3] if media in {"sd", "emmc"} else [0, 1])

    def test_pack_api_accepts_paths_and_does_not_overwrite_ddr_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            loader, ddr = root / "loader.bin", root / "ddr.ini"
            loader.write_bytes(b"loader")
            original = Path(nuwriter.__file__).parent / "sys_cfg" / "nuc980" / "NUC980DK71YC.ini"
            ddr.write_bytes(original.read_bytes())
            images = [{"file": loader, "type": "loader", "offset": 0, "ddr_ini": ddr}]
            with self.assertRaisesRegex(nuwriter.NuWriterError, "cannot overwrite"):
                nuwriter.create_pack_file(images, ddr, media="nand", chip="nuc980")
            self.assertEqual(ddr.read_bytes(), original.read_bytes())
            output = nuwriter.create_pack_file(images, root / "pack.bin", media="nand", chip="nuc980")
            self.assertEqual(nuwriter.parse_pack(output.read_bytes())[0][2], 2)

    def test_conflicting_loader_aliases_are_not_silently_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "loader.bin"
            source.write_bytes(b"loader")
            for values in ({"offset": 0, "address": 0x1000},
                           {"exec_addr": 0x200, "execute_address": 0x8000},
                           {"read_status_cmd": 15, "read_status_command": 255}):
                with self.subTest(values=values):
                    image = {"file": source, "type": "loader", "ddr_ini": "NUC980DK71YC.ini", **values}
                    with self.assertRaisesRegex(nuwriter.NuWriterError, "conflict"):
                        nuwriter.create_pack_file([image], root / "pack.bin", media="nand", chip="nuc980")

    def test_create_pack_file_supports_loader_env_data_for_all_media(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            loader, env, data = root / "loader.bin", root / "env.txt", root / "data.bin"
            loader.write_bytes(b"loader")
            env.write_bytes(b"key=value\r\n")
            data.write_bytes(b"data")
            images = [{"file": str(loader), "offset": "0", "type": 2, "ddr_ini": "NUC980DK71YC.ini",
                       "quad_read_cmd": 107, "read_status_cmd": 15, "write_status_cmd": 31,
                       "status_value": 24, "dummy_byte": 1, "page_size": 2048, "spare_area": 64},
                      {"file": str(env), "offset": "0x80000", "type": "env"},
                      {"file": str(data), "offset": "0x100000", "type": 3}]
            for media in ("spinand", "spinor", "nand", "sd", "emmc"):
                with self.subTest(media=media):
                    output = nuwriter.create_pack_file(images, root / (media + ".bin"), media=media, chip="nuc980")
                    blob = output.read_bytes()
                    children = nuwriter.parse_pack(blob)
                    self.assertEqual([child[2] for child in children], [2, 1, 0])
                    self.assertEqual(children[0][1][:4], b" TVN")
                    self.assertEqual(len(children[1][1]), 0x20000 if media == "spinand" else 0x10000)
                    self.assertEqual(children[2][1], b"data")
                    self.assertEqual(struct.unpack_from("<I", blob, 4)[0], ((len(blob) + 0xFFFF) // 0x10000) * 0x10000)

    def test_sd_partition_json_and_raw_record_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = {"count": 2, "reserved_size": 32, "sizes": [128, 0]}
            output = nuwriter.create_pack_file([{"type": "partition", "partition": settings}], root / "sd.bin", media="emmc", chip="nuc980")
            header, payload, kind = nuwriter.parse_pack(output.read_bytes())[0]
            self.assertEqual((len(payload), kind), (48, 3))
            self.assertEqual(struct.unpack_from("<4I", payload), (0, 2, 32, 0xFFFFFFFF))
            self.assertEqual(struct.unpack_from("<I", header, 4)[0], 0xFFFFFFFF)
            record = root / "partition.bin"
            record.write_bytes(payload)
            raw_output = nuwriter.create_pack_file([{"type": "partition", "file": str(record)}], root / "raw.bin", media="sd", chip="nuc980")
            self.assertEqual(nuwriter.parse_pack(raw_output.read_bytes())[0][1], payload)

    def test_partition_is_rejected_for_flash_and_invalid_geometry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = {"type": "partition", "partition": {"count": 2, "reserved_size": 32, "sizes": [128, 0]}}
            for media in ("spinand", "spinor", "nand"):
                with self.subTest(media=media), self.assertRaises(nuwriter.NuWriterError):
                    nuwriter.create_pack_file([image], root / "bad.bin", media=media, chip="nuc980")
            with self.assertRaises(nuwriter.NuWriterError):
                nuwriter.partition_payload({"count": 2, "reserved_size": 32, "sizes": [0, 0]})

    def test_loader_image_parameters_override_global_storage_and_ddr(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "loader.bin"
            path.write_bytes(b"loader")
            config = fixture_config()
            config.pack = True
            parameters = {"ddr_ini": "NUC980DK71YC.ini", "page_size": 4096, "spare_area": 128,
                          "quad_read_cmd": 0x6B, "read_status_cmd": 0x0F, "write_status_cmd": 0x1F,
                          "status_value": 0x18, "dummy_byte": 1}
            image = nuwriter.Image(path, 2, 0x200, 0, parameters)
            prepared = nuwriter.prepare_image(config, image)
            header = nuwriter.loader_header(config, prepared)
            self.assertEqual(struct.unpack_from("<HH5B", header, 16), (4096, 128, 0x6B, 0x0F, 0x1F, 0x18, 1))
            expected = nuwriter.formatted_ddr(config, "NUC980DK71YC.ini")
            self.assertEqual(prepared.data[:prepared.init_size], expected)

    def test_ma35_json_tags_accept_generator_loader_parameters(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            loader = root / "loader.bin"
            loader.write_bytes(b"loader")
            output = root / "pack.bin"
            config = root / "pack.json"
            config.write_text(nuwriter.json.dumps({"mode": "spinand", "output": str(output), "image": [{
                "file": str(loader), "offset": "0", "type": 2, "execute_address": "0x200",
                "ddr_ini": "NUC980DK71YC.ini", "page_size": 2048, "spare_area": 64,
                "quad_read_cmd": 107, "read_status_cmd": 15, "write_status_cmd": 31,
                "status_value": 24, "dummy_byte": 1}]}), encoding="utf-8")
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(config)]), 0)
            child = nuwriter.parse_pack(output.read_bytes())[0]
            self.assertEqual(child[2], 2)
            self.assertEqual(struct.unpack_from("<HH5B", child[1], 16), (2048, 64, 107, 15, 31, 24, 1))

    def test_environment_defaults_and_growth_for_all_media(self):
        for mode, block_size in (("SPINAND", 0x20000), ("SPINOR", 0x10000),
                                 ("NAND", 0x10000), ("SD", 0x10000)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                config = fixture_config()
                config.mode, config.pack = mode, True
                path = Path(directory) / "env.txt"
                image = nuwriter.Image(path, 1, 0, 0)
                path.write_bytes(b"key=value\r\n")
                prepared = nuwriter.prepare_image(config, image)
                self.assertEqual(len(prepared.data), block_size)
                self.assertEqual(struct.unpack_from("<I", prepared.data)[0], nuwriter.zlib.crc32(prepared.data[4:]))
                path.write_bytes(b"key=" + b"v" * block_size)
                prepared = nuwriter.prepare_image(config, image)
                self.assertEqual(len(prepared.data), block_size * 2)

    def test_environment_explicit_payload_size_and_alignment(self):
        with tempfile.TemporaryDirectory() as directory:
            config = fixture_config()
            config.pack = True
            path = Path(directory) / "env.txt"
            path.write_bytes(b"key=value\n")
            image = nuwriter.Image(path, 1, 0, 0, {"env_size": 0x40000 - 4})
            self.assertEqual(len(nuwriter.prepare_image(config, image).data), 0x40000)
            image.parameters["env_size"] = 123
            with self.assertRaisesRegex(nuwriter.NuWriterError, "align"):
                nuwriter.prepare_image(config, image)

    def test_loader_header_field_widths_are_validated(self):
        config = fixture_config()
        image = nuwriter.Image(Path("loader.bin"), 2, 0x200, 0, {"page_size": 0x10000})
        prepared = nuwriter.PreparedImage(image, b"loader", 6)
        with self.assertRaisesRegex(nuwriter.NuWriterError, "protocol field widths"):
            nuwriter.loader_header(config, prepared)
        with self.assertRaisesRegex(nuwriter.NuWriterError, "Image file is required"):
            nuwriter.prepare_image(config, nuwriter.Image(None, 0, 0, 0))


class CliTests(unittest.TestCase):
    def pack_config(self, directory):
        path = Path(directory) / "data.bin"
        path.write_bytes(b"abc")
        ini = Path(directory) / "run.ini"
        output = Path(directory) / "pack.bin"
        ini.write_text(
            f"[RUN]\nmode=SPINOR\npack=yes\npack_path={output}\n"
            f"[SPINOR]\nrun=program\nimage_num=1\nimage0_type=data\nimage0_path={path}\n",
            encoding="utf-8",
        )
        return ini, output

    def test_check_does_not_import_usb_or_write_pack(self):
        with tempfile.TemporaryDirectory() as directory:
            ini, output = self.pack_config(directory)
            with patch.object(nuwriter.importlib, "import_module", side_effect=AssertionError("USB imported")):
                self.assertEqual(nuwriter.main(["--chip", "nuc980", str(ini), "--check"]), 0)
            self.assertFalse(output.exists())

    def test_offline_pack_runs_without_usb(self):
        with tempfile.TemporaryDirectory() as directory:
            ini, output = self.pack_config(directory)
            with patch.object(nuwriter.importlib, "import_module", side_effect=AssertionError("USB imported")):
                self.assertEqual(nuwriter.main(["--chip", "nuc980", str(ini)]), 0)
            self.assertEqual(nuwriter.parse_pack(output.read_bytes())[0][1], b"abc")

    def test_missing_input_returns_error_before_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            ini, output = self.pack_config(directory)
            (Path(directory) / "data.bin").unlink()
            with patch.object(nuwriter, "discover_devices") as discover:
                self.assertEqual(nuwriter.main(["--chip", "nuc980", str(ini)]), 1)
            discover.assert_not_called()

    def test_pack_output_cannot_overwrite_input(self):
        with tempfile.TemporaryDirectory() as directory:
            ini, output = self.pack_config(directory)
            config = nuwriter.RunConfig(ini)
            config.ini.set("RUN", "pack_path", str(Path(directory) / "data.bin"))
            with patch.object(nuwriter, "RunConfig", return_value=config):
                self.assertEqual(nuwriter.main(["--chip", "nuc980", str(ini)]), 1)
            self.assertEqual((Path(directory) / "data.bin").read_bytes(), b"abc")

    def test_multiple_devices_require_explicit_selection(self):
        devices = [SimpleNamespace(bus=1, port_numbers=(port,), address=port) for port in (3, 2)]
        with self.assertRaisesRegex(nuwriter.NuWriterError, "Multiple"):
            nuwriter.select_devices(devices)
        self.assertEqual(nuwriter.select_devices(devices, selection="1:2"), [devices[1]])
        self.assertEqual(nuwriter.select_devices(devices, all_devices=True), [devices[1], devices[0]])

    def test_partial_bulk_read_is_allowed_only_with_minimum(self):
        device = Mock()
        device.read.return_value = b"abc"
        transport = nuwriter.UsbTransport(device)
        self.assertEqual(transport.read(4096, minimum=3), b"abc")
        with self.assertRaises(nuwriter.NuWriterError):
            transport.read(4096, minimum=4)

    def test_failed_operation_returns_nonzero_and_closes_usb(self):
        with tempfile.TemporaryDirectory() as directory:
            ini, output = self.pack_config(directory)
            config = nuwriter.RunConfig(ini)
            config.pack = False
            config.ini.add_section("DDR")
            config.ini.set("DDR", "ddr", "NUC980DF61YC.ini")
            device = SimpleNamespace(bus=1, port_numbers=(2,), address=3)
            session, writer = Mock(), Mock()
            writer.attach.return_value = {"nand_page_size": 0, "spinand_page_size": 0, "emmc_blocks": 0}
            writer.run.side_effect = nuwriter.NuWriterError("Simulated transfer failure")
            session_class = Mock(return_value=session)
            session_class.device_identity.side_effect = lambda target: (target.bus, target.port_numbers)
            with patch.multiple(nuwriter, RunConfig=Mock(return_value=config),
                                run_pre_attach_hook=Mock(), discover_devices=Mock(return_value=[device]),
                                UsbSession=session_class, NucWriter=Mock(return_value=writer)):
                self.assertEqual(nuwriter.main(["--chip", "nuc980", str(ini)]), 1)
            session.close.assert_called_once()


class CompatibleCliTests(unittest.TestCase):
    def configured_command(self, arguments):
        configurations = []
        with patch.object(nuwriter, "preflight", side_effect=lambda config: configurations.append(config) or []):
            self.assertEqual(nuwriter.main(["--chip", "nuc980"] + arguments + ["--check"]), 0)
        return configurations[0]

    def test_attach_check_uses_ddr_settings_not_run_ini(self):
        with patch.object(nuwriter, "discover_devices") as discover:
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-a", "NUC980DF61YC.ini", "--check"]), 0)
        discover.assert_not_called()

    def test_attach_does_not_program_images(self):
        config = fixture_config()
        config.operation = "attach"
        transport = Mock()
        nuwriter.Nuc980Writer(config, transport).run([])
        transport.write.assert_not_called()

    def test_write_and_verify_map_to_native_image(self):
        config = self.configured_command(["-a", "NUC980DF61YC.ini", "-w", "spinor", "0x200000", "image.bin", "-o", "verify"])
        self.assertEqual((config.mode, config.operation), ("SPINOR", "program_verify"))
        self.assertTrue(config.initialize)
        self.assertEqual(config.images, [nuwriter.Image(Path("image.bin"), 0, 0, 0x200000)])

    def test_separate_write_uses_existing_xusb_without_ddr_initialization(self):
        config = self.configured_command(["-w", "spinor", "0x200000", "image.bin"])
        self.assertFalse(config.initialize)
        self.assertEqual(config.operation, "program")

    def test_sdram_execute_and_emmc_alias(self):
        config = self.configured_command(["-w", "ddr", "0x8000", "image.bin", "-o", "execute"])
        self.assertEqual(config.mode, "SDRAM")
        self.assertEqual(config.text("SDRAM", "option"), "run")
        config = self.configured_command(["-w", "emmc", "0x200000", "image.bin"])
        self.assertEqual(config.mode, "SD")

    def test_read_and_erase_ranges_are_bytes_not_native_blocks(self):
        for flag, operation in (("-r", "read"), ("-e", "erase")):
            with self.subTest(operation=operation):
                arguments = [flag, "nand", "0x20000", "0x40000"]
                if flag == "-r":
                    arguments.append("out.bin")
                config = self.configured_command(arguments)
                self.assertEqual(config.byte_range, (0x20000, 0x40000))
                writer = nuwriter.Nuc980Writer(config, Mock())
                writer.info = {"nand_page_size": 2048, "nand_page_per_block": 64, "nand_block_count": 1024}
                writer.resolve_byte_range()
                prefix = "read" if operation == "read" else "erase"
                self.assertEqual(config.number("NAND", prefix + "_start_blocks"), 1)
                self.assertEqual(config.number("NAND", prefix + "_offset_blocks"), 2)

    def test_unaligned_byte_range_is_rejected_without_transfer(self):
        config = self.configured_command(["-e", "spinor", "1", "0x10000"])
        transport = Mock()
        with self.assertRaisesRegex(nuwriter.NuWriterError, "aligned"):
            nuwriter.Nuc980Writer(config, transport).run([])
        transport.write.assert_not_called()

    def test_read_all_uses_reported_nand_capacity(self):
        config = self.configured_command(["-r", "nand", "all", "out.bin"])
        writer = nuwriter.Nuc980Writer(config, Mock())
        writer.info = {"nand_page_size": 2048, "nand_page_per_block": 64, "nand_block_count": 8}
        writer.resolve_byte_range()
        self.assertEqual(config.number("NAND", "read_offset_blocks"), 8)

    def test_unsupported_commands_fail_before_device_discovery(self):
        commands = (["-w", "otp", "otp.json"], ["-r", "reg", "0xB0000000"],
                    ["-e", "sd", "all"], ["-w", "spinor", "0", "image.bin", "-o", "scrub"],
                    ["-c", "config.json"], ["-s", "sd", "0x1000"])
        for arguments in commands:
            with self.subTest(arguments=arguments), patch.object(nuwriter, "discover_devices") as discover:
                self.assertEqual(nuwriter.main(["--chip", "nuc980"] + arguments), 1)
                discover.assert_not_called()


class CompatibleSafetyTests(unittest.TestCase):
    def test_invalid_ranges_are_rejected_by_check_before_usb(self):
        commands = (["-r", "spinor", "all", "out.bin"],
                    ["-r", "spinor", "all", "out.bin", "--flash-size", "1"],
                    ["-e", "spinor", "1", "0x10000"],
                    ["-r", "sd", "1", "512", "out.bin"],
                    ["-r", "nand", "0xFFFFFFF0", "0x10000", "out.bin"])
        for arguments in commands:
            with self.subTest(arguments=arguments), patch.object(nuwriter, "discover_devices") as discover:
                self.assertEqual(nuwriter.main(["--chip", "nuc980"] + arguments + ["--check"]), 1)
                discover.assert_not_called()

    def test_spi_nor_read_all_accepts_explicit_aligned_capacity(self):
        self.assertEqual(nuwriter.main(["--chip", "nuc980", "-r", "spinor", "all", "out.bin", "--flash-size", "0x800000", "--check"]), 0)

    def test_windows_cli_read_accepts_single_byte_lengths(self):
        for mode, read_size in (("NAND", 1), ("SPINOR", 1), ("SD", 4096), ("SPINAND", 4096)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "read.bin"
                config = fixture_config()
                config.mode, config.operation, config.compatible = mode, "read", True
                config.byte_range = (0, 1)
                config.ini.set(mode, "read_path", str(path))
                transport = Mock()
                transport.read.return_value = b"a" + bytes(read_size - 1)
                writer = nuwriter.Nuc980Writer(config, transport)
                writer.info = {"nand_page_size": 2048, "nand_page_per_block": 64, "nand_block_count": 1024,
                               "spinand_page_size": 2048, "spinand_page_per_block": 64, "spinand_block_count": 1024,
                               "emmc_blocks": 2048}
                writer.run([])
                transport.read.assert_called_once_with(read_size, minimum=1)
                self.assertEqual(path.read_bytes(), b"a")
                self.assertEqual(struct.unpack_from("<I", transport.write.call_args_list[0].args[0], 4)[0], 1)

    def test_query_info_does_not_download_ddr(self):
        config = fixture_config()
        transport = Mock()
        transport.read.return_value = bytes(84)
        nuwriter.Nuc980Writer(config, transport).get_info()
        transport.write.assert_called_once_with(config.user_info())
        transport.send_chunks.assert_not_called()

    def test_cli_read_generates_native_offsets_for_each_media(self):
        capture = CompatibleCliTests().configured_command
        for media, unit, native_offset in (("nand", 4096, 1), ("spinand", 4096, 1),
                                            ("spinor", 65536, 65536), ("sd", 512, 512)):
            with self.subTest(media=media), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "out.bin"
                config = capture(["-r", media, str(unit), str(unit), str(path)])
                transport = Mock()
                transport.read.return_value = bytes(4096)
                writer = nuwriter.Nuc980Writer(config, transport)
                writer.info = {"nand_page_size": 2048, "nand_page_per_block": 2, "nand_block_count": 8,
                               "spinand_page_size": 2048, "spinand_page_per_block": 2, "spinand_block_count": 8,
                               "emmc_blocks": 8}
                writer.run([])
                header = transport.write.call_args_list[0].args[0]
                self.assertEqual(struct.unpack_from("<I", header, 4)[0], unit)
                self.assertEqual(struct.unpack_from("<I", header, 36)[0], native_offset)
                self.assertEqual(path.stat().st_size, unit)

    def test_pack_member_alignment_is_validated_before_programming(self):
        config = fixture_config()
        config.compatible = True
        config.mode = "SPINOR"
        data = struct.pack("<4I", 5, 1, 1, 0xFFFFFFFF) + struct.pack("<4I", 1, 1, 0, 0xFFFFFFFF) + b"a"
        image = nuwriter.PreparedImage(nuwriter.Image(Path("pack.bin"), 3, 0, 0), data, len(data))
        transport = Mock()
        with self.assertRaisesRegex(nuwriter.NuWriterError, "aligned"):
            nuwriter.Nuc980Writer(config, transport).run([image])
        transport.write.assert_not_called()

    def test_massproduct_queries_existing_xusb_and_closes_each_target(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.bin"
            path.write_bytes(b"abc")
            devices = [SimpleNamespace(bus=1, port_numbers=(port,), address=port) for port in (3, 2)]
            sessions, writers = [Mock(), Mock()], [Mock(), Mock()]
            order = []
            for index, writer in enumerate(writers):
                writer.get_info.return_value = {"nand_page_size": 0, "spinand_page_size": 0, "emmc_blocks": 0}
                writer.run.side_effect = lambda prepared, target=index: order.append(target)
            with patch.object(nuwriter, "discover_devices", return_value=devices), \
                 patch.object(nuwriter, "UsbSession", side_effect=sessions) as session_class, \
                 patch.object(nuwriter, "NucWriter", side_effect=writers):
                session_class.device_identity.side_effect = lambda target: (target.bus, target.port_numbers)
                self.assertEqual(nuwriter.main(["--chip", "nuc980", "-m", "-w", "spinor", "0", str(path)]), 0)
            self.assertEqual(order, [0, 1])
            for session, writer in zip(sessions, writers):
                session.close.assert_called_once()
                writer.get_info.assert_called_once()
                writer.attach.assert_not_called()

    def test_invalid_write_options_and_massproduct_read_are_rejected(self):
        commands = (["-w", "spinor", "0", "image.bin", "-o", "execute"],
                    ["-w", "ddr", "0", "image.bin", "-o", "verify"],
                    ["-w", "nand", "0", "loader.bin", "-t", "loader"],
                    ["-m", "-r", "sd", "0", "512", "out.bin"],
                    ["-e", "nand", "all", "-o", "withbad"])
        for arguments in commands:
            with self.subTest(arguments=arguments), patch.object(nuwriter, "discover_devices") as discover:
                self.assertEqual(nuwriter.main(["--chip", "nuc980"] + arguments + ["--check"]), 1)
                discover.assert_not_called()


class PublicApiTests(unittest.TestCase):
    def test_ma35_public_ids_are_not_windows_wire_ids(self):
        self.assertEqual(nuwriter.get_media("spinand"), 4)
        self.assertEqual(nuwriter.MEDIA["SPINAND"], 9)
        self.assertEqual(nuwriter.get_media("emmc"), 2)
        self.assertEqual(nuwriter.get_media("sd"), 7)
        self.assertEqual(nuwriter.get_media("reg"), nuwriter.DEV_UNKNOWN)
        self.assertEqual(nuwriter.get_option("verify"), 3)
        self.assertEqual(nuwriter.get_type("uboot"), 2)
        self.assertEqual(nuwriter.get_type("tfa"), nuwriter.IMG_UNKNOWN)

    def test_program_api_routes_verify_to_existing_cli(self):
        with patch.object(nuwriter, "main", return_value=17) as main:
            self.assertEqual(nuwriter.do_img_program(nuwriter.DEV_SPINAND, 0x200000, "image.bin", nuwriter.OPT_VERIFY, chip="nuc980"), 17)
        main.assert_called_once_with(["-w", "spinand", "0x200000", "image.bin", "-o", "verify", "--chip", "nuc980"])

    def test_attach_and_pack_api_share_cli_settings(self):
        with patch.object(nuwriter, "main", return_value=0) as main:
            self.assertEqual(nuwriter.do_attach("NUC980DK71YC.ini", chip="nuc980", check=True), 0)
            self.assertEqual(main.call_args.args[0], ["-a", "NUC980DK71YC.ini", "--check", "--chip", "nuc980"])
            nuwriter.do_pack_program(nuwriter.DEV_SPINAND, "pack.bin", chip="nuc980", ddr="NUC980DK71YC.ini")
            self.assertEqual(main.call_args.args[0], ["-w", "spinand", "pack.bin", "--chip", "nuc980", "--ddr", "NUC980DK71YC.ini"])
            nuwriter.do_pack("pack.json", chip="nuc980", media=nuwriter.DEV_SPINAND, output="pack.bin")
            self.assertEqual(main.call_args.args[0], ["-p", "pack.json", "--chip", "nuc980", "--media", "spinand", "--output", "pack.bin"])

    def test_read_default_is_one_byte_and_zero_length_means_all(self):
        with patch.object(nuwriter, "main", return_value=0) as main:
            nuwriter.do_img_read(nuwriter.DEV_NAND, 0, "out.bin", chip="nuc980")
            self.assertEqual(main.call_args.args[0], ["-r", "nand", "0x0", "0x1", "out.bin", "--chip", "nuc980"])
            nuwriter.do_img_read("spinand", 0, "out.bin", length=0, chip="nuc980")
            self.assertEqual(main.call_args.args[0], ["-r", "spinand", "all", "out.bin", "--chip", "nuc980"])

    def test_erase_all_and_range_use_byte_arguments(self):
        with patch.object(nuwriter, "main", return_value=0) as main:
            nuwriter.do_img_erase(nuwriter.DEV_SPINAND, 0, chip="nuc980")
            self.assertEqual(main.call_args.args[0], ["-e", "spinand", "all", "--chip", "nuc980"])
            nuwriter.do_img_erase(nuwriter.DEV_SPINAND, 0x20000, 0x40000, chip="nuc980")
            self.assertEqual(main.call_args.args[0], ["-e", "spinand", "0x20000", "0x40000", "--chip", "nuc980"])

    def test_loader_api_passes_windows_settings_and_initialization(self):
        with patch.object(nuwriter, "main", return_value=0) as main:
            nuwriter.do_img_program(nuwriter.DEV_SPINAND, 0, "loader.bin", chip="nuc980", image_type=nuwriter.IMG_UBOOT,
                                   exec_addr=0x200, ddr="NUC980DK71YC.ini", initialize=True)
        self.assertEqual(main.call_args.args[0], ["-w", "spinand", "0x0", "loader.bin", "-a",
                                                "--chip", "nuc980", "--ddr", "NUC980DK71YC.ini", "--exec-addr", "512", "--type", "uboot"])

    def test_invalid_api_requests_do_not_reach_hardware_entry(self):
        with patch.object(nuwriter, "main") as main:
            for operation in (lambda: nuwriter.do_img_program("reg", 0, "image.bin", chip="nuc980"),
                              lambda: nuwriter.do_img_erase("spinand", 1, 0, chip="nuc980"),
                              lambda: nuwriter.do_img_read("spinand", 1, "out.bin", length=0, chip="nuc980"),
                              lambda: nuwriter.do_img_program("spinand", 0, "image.bin", option="scrub", chip="nuc980"),
                              lambda: nuwriter.do_img_program("spinand", 0, "image.bin", image_type=1, chip="nuc980"),
                              lambda: nuwriter.do_img_read("spinand", 0, "out.bin")):
                with self.assertRaises(nuwriter.NuWriterError):
                    operation()
            main.assert_not_called()

    def test_massproduct_switch_keeps_api_reads_single_target(self):
        with patch.object(nuwriter, "mp_mode", False), patch.object(nuwriter, "main", return_value=0) as main:
            nuwriter.switch_mp_mode(True)
            nuwriter.do_img_program("spinand", 0, "image.bin", chip="nuc980")
            self.assertIn("-m", main.call_args.args[0])
            nuwriter.do_img_read("spinand", 0, "out.bin", chip="nuc980")
            self.assertNotIn("-m", main.call_args.args[0])

    def test_no_arguments_prints_help_like_ma35_without_usb(self):
        with patch.object(nuwriter, "discover_devices") as discover:
            self.assertEqual(nuwriter.main([]), 0)
            discover.assert_not_called()

    def test_api_argument_errors_do_not_exit_the_calling_process(self):
        with patch.object(nuwriter, "discover_devices") as discover:
            with self.assertRaisesRegex(nuwriter.NuWriterError, "Invalid API arguments"):
                nuwriter.do_img_read(nuwriter.DEV_SD, 0, "out.bin", chip="nuc980", timeout=0, check=True)
            discover.assert_not_called()

    def test_api_passes_usb_trace_without_changing_operation(self):
        with patch.object(nuwriter, "main", return_value=0) as main:
            nuwriter.do_img_read("spinand", 0, "probe.bin", chip="nuc980", check=True, trace_usb=True)
        main.assert_called_once_with(["-r", "spinand", "0x0", "0x1", "probe.bin", "--check", "--trace-usb", "--chip", "nuc980"])


class DramDownloadTests(unittest.TestCase):
    def test_cli_prepares_kernel_and_dtb_before_usb_access(self):
        with tempfile.TemporaryDirectory() as directory:
            kernel, dtb = Path(directory) / "zImage", Path(directory) / "board.dtb"
            kernel.write_bytes(b"kernel")
            dtb.write_bytes(b"device tree")
            original = nuwriter.preflight
            captured = []
            def prepare(config):
                result = original(config)
                captured.append(result)
                return result
            with patch.object(nuwriter, "preflight", side_effect=prepare), \
                 patch.object(nuwriter, "discover_devices") as discover:
                result = nuwriter.main(["--chip", "nuc980", "-a", "NUC980DK71YC.ini", "-w", "ddr", "0x8000", str(kernel),
                                        "-o", "execute", "--dtb", str(dtb), "--dtb-addr", "0x1400000", "--check"])
            self.assertEqual(result, 0)
            self.assertEqual(captured, [(b"kernel", 0x8000, True, b"device tree", 0x1400000)])
            discover.assert_not_called()

    def test_dtb_options_are_paired_and_ddr_only(self):
        cases = (["-w", "ddr", "0x8000", "zImage", "--dtb", "board.dtb"],
                 ["-w", "ddr", "0x8000", "zImage", "--dtb-addr", "0x1400000"],
                 ["-w", "spinand", "0", "image.bin", "--dtb", "board.dtb", "--dtb-addr", "0x1400000"],
                 ["-a", "NUC980DK71YC.ini", "--dtb", "board.dtb", "--dtb-addr", "0x1400000"])
        with patch.object(nuwriter, "discover_devices") as discover:
            for arguments in cases:
                with self.subTest(arguments=arguments):
                    self.assertEqual(nuwriter.main(["--chip", "nuc980"] + arguments + ["--check"]), 1)
            discover.assert_not_called()

    def test_dram_and_dtb_ranges_cannot_overlap(self):
        with tempfile.TemporaryDirectory() as directory:
            kernel, dtb = Path(directory) / "kernel", Path(directory) / "board.dtb"
            kernel.write_bytes(bytes(64))
            dtb.write_bytes(bytes(32))
            with patch.object(nuwriter, "discover_devices") as discover:
                result = nuwriter.main(["--chip", "nuc980", "-w", "ddr", "0x8000", str(kernel), "--dtb", str(dtb),
                                        "--dtb-addr", "0x8020", "--check"])
            self.assertEqual(result, 1)
            discover.assert_not_called()

    def test_api_passes_dtb_settings_to_the_existing_cli(self):
        with patch.object(nuwriter, "main", return_value=0) as main:
            nuwriter.do_img_program(nuwriter.DEV_DDR_SRAM, 0x8000, "zImage", nuwriter.OPT_EXECUTE,
                                   chip="nuc980", dtb="board.dtb", dtb_addr=0x1400000, check=True)
        main.assert_called_once_with(["-w", "ddr", "0x8000", "zImage", "-o", "execute", "--check",
                                      "--chip", "nuc980", "--dtb", "board.dtb", "--dtb-addr", str(0x1400000)])

    def test_bootargs_override_changes_downloaded_copy_not_source_dtb(self):
        from pyfdt.pyfdt import FdtBlobParse
        source = PROJECT_ROOT / "sample" / "nuc980-iot-128m-bmc.dtb"
        original = source.read_bytes()
        bootargs = "noinitrd ubi.mtd=rofs root=ubi0:rootfs rootfstype=ubifs console=ttyS0,115200n8"
        patched = nuwriter.dtb_with_bootargs(original, bootargs)
        tree = FdtBlobParse(io.BytesIO(patched)).to_fdt()
        self.assertEqual(tree.resolve_path("/chosen/bootargs").strings, [bootargs])
        self.assertEqual(tree.resolve_path("/apb/spi@b0060000/flash@0/partition@3/label").strings, ["rofs"])
        self.assertEqual(source.read_bytes(), original)

    def test_bootargs_without_dtb_or_invalid_dtb_fails_offline(self):
        with patch.object(nuwriter, "discover_devices") as discover:
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-w", "ddr", "0x8000", "zImage", "--bootargs", "root=ubi0:rootfs", "--check"]), 1)
            discover.assert_not_called()
        with self.assertRaisesRegex(nuwriter.NuWriterError, "Cannot update DTB"):
            nuwriter.dtb_with_bootargs(b"not a DTB", "root=ubi0:rootfs")

    def test_listing_or_version_cannot_ignore_dram_options(self):
        for arguments in (["--list", "--bootargs", "root=ubi0:rootfs"],
                          ["--list", "--bootargs", ""],
                          ["--version", "--dtb", "board.dtb", "--dtb-addr", "0x1400000"]):
            with self.subTest(arguments=arguments), patch.object(nuwriter, "discover_devices") as discover:
                with self.assertRaises(SystemExit) as raised:
                    nuwriter.main(arguments)
                self.assertEqual(raised.exception.code, 2)
                discover.assert_not_called()


class CompatiblePackTests(unittest.TestCase):
    def test_pack_switch_overrides_ini_run_operation_without_usb(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "data.bin"
            image.write_bytes(b"abc")
            ini = Path(directory) / "config.ini"
            output = Path(directory) / "pack.bin"
            for mode, operation in (("SPINOR", "read"), ("SD", "format")):
                with self.subTest(mode=mode):
                    ini.write_text(f"[RUN]\nmode={mode}\npack=no\n[{mode}]\nrun={operation}\nimage_num=1\nimage0_type=data\nimage0_path={image}\n", encoding="utf-8")
                    with patch.object(nuwriter, "discover_devices") as discover:
                        self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(ini), "--output", str(output)]), 0)
                    discover.assert_not_called()
                    self.assertEqual(nuwriter.parse_pack(output.read_bytes())[0][1], b"abc")

    def test_json_image_list_produces_nuc980_not_ma35_pack(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "image.bin"
            image.write_bytes(b"abc")
            config = Path(directory) / "config.json"
            output = Path(directory) / "pack.bin"
            config.write_text(nuwriter.json.dumps({"image": [{"file": str(image), "offset": "0x200000", "type": 3}]}), encoding="utf-8")
            with patch.object(nuwriter.importlib, "import_module", side_effect=AssertionError("USB imported")):
                self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(config), "--media", "spinor", "--output", str(output), "--check"]), 0)
                self.assertFalse(output.exists())
                self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(config), "--media", "spinor", "--output", str(output)]), 0)
            data = output.read_bytes()
            self.assertEqual(struct.unpack_from("<I", data)[0], 5)
            header, payload, kind = nuwriter.parse_pack(data)[0]
            self.assertEqual((struct.unpack_from("<I", header, 4)[0], payload, kind), (0x200000, b"abc", 0))

    def test_json_does_not_reinterpret_tfa_type_as_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(nuwriter.json.dumps({"mode": "SPINOR", "image": [{"file": "image.bin", "type": 1}]}), encoding="utf-8")
            with patch.object(nuwriter, "discover_devices") as discover:
                self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(path), "--check"]), 1)
            discover.assert_not_called()

    def test_json_loader_requires_explicit_boot_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(nuwriter.json.dumps({"mode": "SPINOR", "image": [{"file": "loader.bin", "type": 2}]}), encoding="utf-8")
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(path), "--check"]), 1)

    def test_json_loader_encodes_explicit_spinand_boot_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "loader.bin"
            image.write_bytes(b"abc")
            path, output = Path(directory) / "pack.json", Path(directory) / "pack.bin"
            document = {"mode": "SPINAND", "ddr": "NUC980DF61YC.ini", "output": str(output),
                        "storage": {"page_size": 2048, "spare_area": 64, "quad_read_command": 107,
                                    "read_status_command": 255, "write_status_command": 255,
                                    "status_value": 255, "dummy_bytes": 1},
                        "image": [{"file": str(image), "offset": "0", "type": 2, "exec_addr": "0x200"}]}
            path.write_text(nuwriter.json.dumps(document), encoding="utf-8")
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(path)]), 0)
            header, payload, kind = nuwriter.parse_pack(output.read_bytes())[0]
            self.assertEqual(kind, 2)
            self.assertEqual(struct.unpack_from("<HH5B", payload, 16), (2048, 64, 107, 255, 255, 255, 1))


class EraseTimeoutTests(unittest.TestCase):
    def writer(self, transport, operation_timeout=300000):
        config = fixture_config()
        config.mode = "SPINAND"
        config.ini.set("SPINAND", "erase_all", "no")
        config.ini.set("SPINAND", "erase_start_blocks", "0")
        config.ini.set("SPINAND", "erase_offset_blocks", "1024")
        return nuwriter.Nuc980Writer(config, transport, operation_timeout=operation_timeout)

    def test_erase_ack_and_progress_use_operation_timeout(self):
        transport = Mock()
        transport.read_word.side_effect = [0x89, 1024, 0, 100]
        with patch.object(nuwriter.time, "monotonic", return_value=0):
            self.writer(transport).erase()
        self.assertEqual([call.kwargs["timeout"] for call in transport.read_word.call_args_list], [300000] * 4)
        header = transport.write.call_args.args[0]
        self.assertEqual(struct.unpack_from("<3I", header, 28), (1, 1024, 0))
        self.assertEqual(struct.unpack_from("<I", header, 8)[0], 0xFFFFFFFF)

    def test_remaining_budget_does_not_restart_for_each_word(self):
        transport = Mock()
        writer = self.writer(transport)
        with patch.object(nuwriter.time, "monotonic", side_effect=[1, 3]):
            writer.read_erase_word("test acknowledgement", 10)
            writer.read_erase_word("test progress", 10)
        self.assertEqual([call.kwargs["timeout"] for call in transport.read_word.call_args_list], [9000, 7000])

    def test_expired_budget_does_not_issue_another_usb_read(self):
        transport = Mock()
        with patch.object(nuwriter.time, "monotonic", return_value=11):
            with self.assertRaisesRegex(nuwriter.NuWriterError, "Timed out waiting for test progress"):
                self.writer(transport).read_erase_word("test progress", 10)
        transport.read_word.assert_not_called()

    def test_timeout_identifies_ack_block_count_or_progress(self):
        cases = (([OSError(10060, "Operation timed out")], "command acknowledgement"),
                 ([0x89, OSError(10060, "Operation timed out")], "block count"),
                 ([0x89, 1024, 0, OSError(10060, "Operation timed out")], "progress (last status=0)"))
        for replies, stage in cases:
            with self.subTest(stage=stage):
                transport = Mock()
                transport.read_word.side_effect = replies
                with patch.object(nuwriter.time, "monotonic", return_value=0):
                    with self.assertRaises(nuwriter.NuWriterError) as raised:
                        self.writer(transport).erase()
                self.assertIn(stage, str(raised.exception))
                self.assertIn("10060", str(raised.exception))

    def test_media_selection_timeout_has_erase_context(self):
        transport = Mock()
        transport.set_type.side_effect = OSError(10060, "Operation timed out")
        with self.assertRaisesRegex(nuwriter.NuWriterError, "SPINAND erase media selection"):
            self.writer(transport).erase()
        transport.write.assert_not_called()

    def test_transport_read_override_keeps_default_timeout_unchanged(self):
        device = Mock()
        device.read.return_value = bytes(4)
        transport = nuwriter.UsbTransport(device, timeout=10000)
        transport.read_word(timeout=300000)
        transport.read_word()
        self.assertEqual([call.kwargs["timeout"] for call in device.read.call_args_list], [300000, 10000])
        self.assertEqual(transport.timeout, 10000)


class WindowsEraseProtocolTests(unittest.TestCase):
    def writer(self, transport, erase_all):
        config = fixture_config()
        config.mode = "SPINAND"
        config.ini.set("SPINAND", "erase_all", "yes" if erase_all else "no")
        config.ini.set("SPINAND", "erase_start_blocks", "0")
        config.ini.set("SPINAND", "erase_offset_blocks", "1024")
        writer = nuwriter.Nuc980Writer(config, transport)
        writer.info = {"spinand_block_count": 1024, "spinand_page_size": 2048,
                       "spinand_page_per_block": 64, "spinand_die": 0}
        return writer

    def test_range_finishes_at_100_percent_without_another_read(self):
        transport = Mock()
        transport.read_word.side_effect = [0x89, 1024, 0, 50, 100]
        self.writer(transport, False).erase()
        self.assertEqual(transport.read_word.call_count, 5)
        header = transport.write.call_args.args[0]
        self.assertEqual(struct.unpack_from("<I", header, 8)[0], 0xFFFFFFFF)
        self.assertEqual(struct.unpack_from("<3I", header, 28), (1, 1024, 0))

    def test_all_uses_block_indexes_not_100_percent(self):
        transport = Mock()
        transport.read_word.side_effect = [0x89, 1024, 0, 100, 1023]
        self.writer(transport, True).erase()
        self.assertEqual(transport.read_word.call_count, 5)
        header = transport.write.call_args.args[0]
        self.assertEqual(struct.unpack_from("<I", header, 8)[0], 0xFFFFFFFF)
        self.assertEqual(struct.unpack_from("<3I", header, 28), (0, 1024, 0))

    def test_bad_ack_is_rejected_before_reading_block_count(self):
        transport = Mock()
        transport.read_word.return_value = 0x8A
        with self.assertRaisesRegex(nuwriter.NuWriterError, "Unexpected SPI NAND erase ACK"):
            self.writer(transport, True).erase()
        self.assertEqual(transport.read_word.call_count, 1)

    def test_wrong_block_count_is_rejected_before_progress(self):
        transport = Mock()
        transport.read_word.side_effect = [0x89, 512]
        with self.assertRaisesRegex(nuwriter.NuWriterError, "block-count mismatch"):
            self.writer(transport, True).erase()
        self.assertEqual(transport.read_word.call_count, 2)

    def test_firmware_error_sentinel_is_not_completion(self):
        for erase_all in (True, False):
            with self.subTest(erase_all=erase_all):
                transport = Mock()
                transport.read_word.side_effect = [0x89, 1024, 0xFFFF]
                with self.assertRaises(nuwriter.NuWriterError):
                    self.writer(transport, erase_all).erase()

    def test_multi_die_uses_combined_block_count(self):
        transport = Mock()
        transport.read_word.side_effect = [0x89, 2048, 0, 2047]
        writer = self.writer(transport, True)
        writer.info["spinand_die"] = 1
        self.assertEqual(writer.capacity(), 0x10000000)
        writer.erase()
        header = transport.write.call_args.args[0]
        self.assertEqual(struct.unpack_from("<I", header, 32)[0], 2048)


class BatchScriptAvailabilityTests(unittest.TestCase):
    def test_missing_external_board_scripts_skip_integration_tests(self):
        with patch.object(Path, "is_dir", return_value=False):
            with self.assertRaisesRegex(unittest.SkipTest, "Sibling board scripts"):
                BatchScriptTests.setUpClass()

    def test_available_external_board_scripts_keep_integration_tests_enabled(self):
        with patch.object(Path, "is_dir", return_value=True):
            BatchScriptTests.setUpClass()


@unittest.skipUnless(os.name == "nt", "Windows batch scripts require cmd.exe")
class BatchScriptTests(unittest.TestCase):
    pack_scripts = (
        ("pack_spinand.bat", "spinand", "nuwriter-pack-spinand.bin"),
        ("pack_spinor.bat", "spinor", "nuwriter-pack-spinor.bin"),
        ("pack_nand.bat", "nand", "nuwriter-pack-nand.bin"),
        ("pack_sd_emmc.bat", "sd", "nuwriter-pack-sd-emmc.bin"),
    )

    @classmethod
    def setUpClass(cls):
        board = PROJECT_ROOT.parent / "numaker-iot-nuc980g2"
        if not board.is_dir():
            raise unittest.SkipTest("Sibling board scripts are not available in this checkout")

    def run_batch(self, fail_stage=None, missing_pack=False, missing_python=False, fail_code=17,
                  script_name="erase_flash_spinand.bat", check_only=False, missing_dtb=False,
                  mode=None, missing_boot_image=False, wrong_boot_address=False, trace_usb=False,
                  pack_arguments=None, missing_pack_config=False):
        with tempfile.TemporaryDirectory(prefix="nuwriter batch ! ") as directory:
            root = Path(directory)
            board = root / "numaker-iot-nuc980g2"
            tool = root / "NUC980_PyNuWriter"
            board.mkdir()
            (tool / "sys_cfg").mkdir(parents=True)
            source = PROJECT_ROOT.parent / "numaker-iot-nuc980g2" / script_name
            batch = board / source.name
            batch.write_bytes(source.read_bytes())
            (tool / "sys_cfg" / "NUC980DK71YC.ini").write_text("test settings", encoding="ascii")
            if not missing_pack and script_name == "erase_flash_spinand.bat":
                (board / "nuwriter-pack-spinand.bin").write_bytes(b"test pack")
            kernel = bytearray(48)
            struct.pack_into("<I", kernel, 36, 0x016F2818)
            (board / "zImage").write_bytes(kernel)
            if not missing_dtb:
                (board / "nuc980-iot-128m-bmc.dtb").write_bytes(b"simulated DTB")
            for name, base in (("u-boot.bin", 0x00E00000), ("u-boot-spl.bin", 0x200)):
                if missing_boot_image and name == ("u-boot-spl.bin" if mode == "with-spl" else "u-boot.bin"):
                    continue
                image = bytearray(96)
                struct.pack_into("<I", image, 0, 0xEA000001)
                vector = 0x100000 if wrong_boot_address else base + 64
                struct.pack_into("<7I", image, 32, *([vector] * 7))
                (board / name).write_bytes(image)
            (tool / "ch341_reset_uart.py").write_text("raise SystemExit(0)\n", encoding="ascii")
            (tool / "nuwriter.py").write_text(
                "import json, os, sys\n"
                "arguments = sys.argv[1:]\n"
                "stage = 'check' if '--check' in arguments else 'pack' if '-p' in arguments else 'attach' if '-a' in arguments else 'erase' if '-e' in arguments else 'download' if 'ddr' in arguments else 'flash'\n"
                "code = int(os.environ['BATCH_FAIL_CODE']) if stage == os.environ.get('BATCH_FAIL_STAGE') else 0\n"
                "pack_output = arguments[arguments.index('--output') + 1] if '-p' in arguments else None\n"
                "if stage == 'pack' and code == 0:\n"
                "    with open(pack_output, 'wb') as output:\n"
                "        output.write(b'test generated pack')\n"
                "with open(os.environ['BATCH_TRACE'], 'a', encoding='utf-8') as output:\n"
                "    print(json.dumps({'stage': stage, 'arguments': arguments, 'cwd': os.getcwd(), 'output_exists': bool(pack_output and os.path.isfile(pack_output))}), file=output)\n"
                "sys.exit(code)\n",
                encoding="ascii",
            )
            trace = root / "trace.jsonl"
            working = root / "unrelated working directory"
            working.mkdir()
            if pack_arguments is not None:
                configuration = working / "pack config !"
                configuration.mkdir()
                (configuration / "payload.bin").write_bytes(b"test payload")
                if not missing_pack_config:
                    (configuration / "input.json").write_text(
                        '{"image": [{"file": "payload.bin", "offset": "0", "type": 0}]}',
                        encoding="ascii",
                    )
            environment = os.environ.copy()
            environment["PYTHON"] = str(root / "missing-python.exe") if missing_python else sys.executable
            environment["BATCH_TRACE"] = str(trace)
            environment["BATCH_FAIL_STAGE"] = fail_stage or ""
            environment["BATCH_FAIL_CODE"] = str(fail_code)
            arguments = ([mode] if mode is not None else []) + (["--check"] if check_only else [])
            arguments += (["--trace-usb"] if trace_usb else [])
            arguments += pack_arguments if pack_arguments is not None else []
            command = subprocess.list2cmdline([str(batch)] + arguments)
            shell = subprocess.list2cmdline([environment.get("COMSPEC", "cmd.exe")])
            result = subprocess.run(
                f'{shell} /d /s /c "{command}"',
                cwd=working, env=environment, capture_output=True, text=True, timeout=15,
            )
            records = [nuwriter.json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()] if trace.exists() else []
            return result, records

    def test_pack_batches_check_then_generate_from_the_json_directory(self):
        for script, media, output_name in self.pack_scripts:
            with self.subTest(script=script):
                result, records = self.run_batch(script_name=script, pack_arguments=["pack config !\\input.json"])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([record["stage"] for record in records], ["check", "pack"])
                arguments = records[1]["arguments"]
                self.assertEqual(arguments[0], "-p")
                self.assertEqual(Path(arguments[1]).name, "input.json")
                self.assertTrue(Path(arguments[1]).is_absolute())
                self.assertEqual(arguments[2:4], ["--media", media])
                self.assertEqual(arguments[4], "--output")
                self.assertEqual(Path(arguments[5]).name, output_name)
                self.assertEqual(Path(arguments[5]).parent.name, "numaker-iot-nuc980g2")
                self.assertEqual(records[0]["arguments"], arguments + ["--check"])
                self.assertEqual([record["cwd"] for record in records], [str(Path(arguments[1]).parent)] * 2)
                self.assertFalse(records[0]["output_exists"])
                self.assertTrue(records[1]["output_exists"])

    def test_pack_batches_check_only_do_not_generate(self):
        for script, _, _ in self.pack_scripts:
            with self.subTest(script=script):
                result, records = self.run_batch(
                    script_name=script, pack_arguments=["pack config !\\input.json", "--check"],
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([record["stage"] for record in records], ["check"])
                self.assertFalse(records[0]["output_exists"])

    def test_pack_batches_resolve_output_override_from_the_calling_directory(self):
        for script, _, _ in self.pack_scripts:
            for check_only in (False, True):
                with self.subTest(script=script, check_only=check_only):
                    arguments = ["pack config !\\input.json", "custom pack !.bin"]
                    result, records = self.run_batch(
                        script_name=script, pack_arguments=arguments + (["--check"] if check_only else []),
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    output = Path(records[0]["arguments"][5])
                    self.assertEqual(output.name, "custom pack !.bin")
                    self.assertEqual(output.parent.name, "unrelated working directory")
                    self.assertEqual([record["stage"] for record in records], ["check"] if check_only else ["check", "pack"])
                    self.assertEqual(records[-1]["output_exists"], not check_only)

    def test_pack_batches_stop_at_failure_and_preserve_nonzero_exit_codes(self):
        for stage in ("check", "pack"):
            for code in (17, -1):
                with self.subTest(stage=stage, code=code):
                    result, records = self.run_batch(
                        script_name="pack_spinand.bat", pack_arguments=["pack config !\\input.json"],
                        fail_stage=stage, fail_code=code,
                    )
                    self.assertEqual(result.returncode & 0xFFFFFFFF, code & 0xFFFFFFFF, result.stdout + result.stderr)
                    self.assertEqual([record["stage"] for record in records], ["check"] if stage == "check" else ["check", "pack"])
                    self.assertFalse(any(record["output_exists"] for record in records))
                    self.assertIn("Remaining steps skipped", result.stderr)

    def test_pack_batch_missing_inputs_stop_before_generation(self):
        for settings in ({"missing_pack_config": True}, {"missing_python": True}):
            with self.subTest(settings=settings):
                result, records = self.run_batch(
                    script_name="pack_spinand.bat", pack_arguments=["pack config !\\input.json"], **settings,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(records, [])

    def test_pack_batch_rejects_invalid_arguments(self):
        for arguments in ([], ["--check"], ["pack config !\\input.json", "--check", "extra"],
                          ["pack config !\\input.json", "output.bin", "--wrong"],
                          ["pack config !\\input.json", "output.bin", "--check", "extra"]):
            with self.subTest(arguments=arguments):
                result, records = self.run_batch(script_name="pack_spinand.bat", pack_arguments=arguments)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(records, [])
                self.assertIn("Usage:", result.stderr)

    def test_batch_checks_initializes_erases_then_programs_from_any_directory(self):
        result, records = self.run_batch()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([record["stage"] for record in records], ["check", "attach", "erase", "flash"])
        self.assertEqual(records[2]["arguments"], ["-e", "spinand", "all"])
        self.assertEqual(records[3]["arguments"][:2], ["-w", "spinand"])
        self.assertEqual(Path(records[1]["arguments"][1]).name, "NUC980DK71YC.ini")
        self.assertEqual(Path(records[1]["arguments"][1]).parent.parent.name, "NUC980_PyNuWriter")
        pack = records[3]["arguments"][2]
        self.assertTrue(Path(pack).is_absolute())
        self.assertEqual(Path(pack).name, "nuwriter-pack-spinand.bin")
        ddr = records[1]["arguments"][1]
        self.assertEqual(records[0]["arguments"], ["-w", "spinand", pack, "--ddr", ddr, "--check"])
        self.assertEqual(records[3]["arguments"], ["-w", "spinand", pack, "--ddr", ddr])

    def test_batch_aborts_at_each_failure_and_preserves_exit_code(self):
        stages = ["check", "attach", "erase", "flash"]
        for index, stage in enumerate(stages):
            with self.subTest(stage=stage):
                result, records = self.run_batch(fail_stage=stage)
                self.assertEqual(result.returncode, 17, result.stdout + result.stderr)
                self.assertEqual([record["stage"] for record in records], stages[:index + 1])
                self.assertIn("Remaining steps skipped", result.stderr)

    def test_batch_missing_pack_stops_before_initialization(self):
        result, records = self.run_batch(missing_pack=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(records, [])
        self.assertIn("Missing pack image", result.stderr)

    def test_batch_missing_python_stops_before_initialization(self):
        result, records = self.run_batch(missing_python=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(records, [])

    def test_batch_negative_exit_code_does_not_continue_to_programming(self):
        result, records = self.run_batch(fail_stage="erase", fail_code=-1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([record["stage"] for record in records], ["check", "attach", "erase"])
        self.assertIn("Remaining steps skipped", result.stderr)

    def test_dram_batch_only_checks_initializes_then_executes_dram(self):
        result, records = self.run_batch(script_name="dram_download_openbmc.bat")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([record["stage"] for record in records], ["check", "attach", "download"])
        arguments = records[-1]["arguments"]
        self.assertEqual(arguments[:3], ["-w", "ddr", "0x8000"])
        self.assertEqual(Path(arguments[3]).name, "zImage")
        self.assertEqual(arguments[arguments.index("--dtb-addr") + 1], "0x1400000")
        self.assertEqual(Path(arguments[arguments.index("--dtb") + 1]).name, "nuc980-iot-128m-bmc.dtb")
        self.assertIn("ubi.mtd=rofs", arguments[arguments.index("--bootargs") + 1])
        self.assertIn("root=ubi0:rootfs", arguments[arguments.index("--bootargs") + 1])
        self.assertNotIn("-e", arguments)
        self.assertNotIn("spinand", arguments)

    def test_dram_batch_check_only_never_initializes(self):
        result, records = self.run_batch(script_name="dram_download_openbmc.bat", check_only=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([record["stage"] for record in records], ["check"])

    def test_dram_batch_trace_reaches_attach_and_download(self):
        result, records = self.run_batch(script_name="dram_download_openbmc.bat", trace_usb=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([record["stage"] for record in records], ["check", "attach", "download"])
        self.assertNotIn("--trace-usb", records[0]["arguments"])
        self.assertIn("--trace-usb", records[1]["arguments"])
        self.assertIn("--trace-usb", records[2]["arguments"])

    def test_dram_batch_stops_at_each_failed_stage(self):
        stages = ["check", "attach", "download"]
        for index, stage in enumerate(stages):
            with self.subTest(stage=stage):
                result, records = self.run_batch(script_name="dram_download_openbmc.bat", fail_stage=stage)
                self.assertEqual(result.returncode, 17, result.stdout + result.stderr)
                self.assertEqual([record["stage"] for record in records], stages[:index + 1])

    def test_dram_batch_missing_dtb_stops_before_board_access(self):
        result, records = self.run_batch(script_name="dram_download_openbmc.bat", missing_dtb=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(records, [])

    def test_uboot_batch_selects_correct_image_and_dram_address(self):
        for mode, name, address in (("without-spl", "u-boot.bin", "0x00e00000"),
                                     ("with-spl", "u-boot-spl.bin", "0x200")):
            with self.subTest(mode=mode):
                result, records = self.run_batch(script_name="dram_download_uboot.bat", mode=mode)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([record["stage"] for record in records], ["check", "attach", "download"])
                arguments = records[-1]["arguments"]
                self.assertEqual(arguments[:3], ["-w", "ddr", address])
                self.assertEqual(Path(arguments[3]).name, name)
                self.assertEqual(arguments[-2:], ["-o", "execute"])
                self.assertFalse(any("-e" in record["arguments"] or "spinand" in record["arguments"] for record in records))
                if mode == "with-spl":
                    self.assertIn("main U-Boot from SPI NAND", result.stdout)

    def test_uboot_batch_check_only_never_initializes(self):
        for mode in ("without-spl", "with-spl"):
            with self.subTest(mode=mode):
                result, records = self.run_batch(script_name="dram_download_uboot.bat", mode=mode, check_only=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([record["stage"] for record in records], ["check"])

    def test_uboot_batch_stops_at_each_failure(self):
        stages = ["check", "attach", "download"]
        for mode in ("without-spl", "with-spl"):
            for index, stage in enumerate(stages):
                with self.subTest(mode=mode, stage=stage):
                    result, records = self.run_batch(script_name="dram_download_uboot.bat", mode=mode, fail_stage=stage)
                    self.assertEqual(result.returncode, 17, result.stdout + result.stderr)
                    self.assertEqual([record["stage"] for record in records], stages[:index + 1])

    def test_uboot_batch_rejects_missing_image_or_wrong_entry_before_usb(self):
        for mode in ("without-spl", "with-spl"):
            for settings in ({"missing_boot_image": True}, {"wrong_boot_address": True}):
                with self.subTest(mode=mode, settings=settings):
                    result, records = self.run_batch(script_name="dram_download_uboot.bat", mode=mode, **settings)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(records, [])

    def test_uboot_batch_requires_an_explicit_supported_mode(self):
        for mode in (None, "other"):
            with self.subTest(mode=mode):
                result, records = self.run_batch(script_name="dram_download_uboot.bat", mode=mode)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(records, [])


class SessionTests(unittest.TestCase):
    def test_ma35_session_requires_endpoint_one_and_preserves_legacy_rejection(self):
        device = self.device((0x01, 0x81))
        core, util = self.modules()
        with patch.object(nuwriter.importlib, "import_module", side_effect=[core, util]):
            session = nuwriter.UsbSession(device, 10000, profile=nuwriter.MA35_PROFILE)
            self.assertEqual(session.transport.out_endpoint, 1)
            session.close()
        device = self.device((0x02, 0x81))
        core, util = self.modules()
        with patch.object(nuwriter.importlib, "import_module", side_effect=[core, util]):
            with self.assertRaisesRegex(nuwriter.NuWriterError, "MA35"):
                nuwriter.UsbSession(device, 10000, profile=nuwriter.MA35_PROFILE)
        device.write.assert_not_called()

    def device(self, endpoints=(0x02, 0x81), address=3):
        device = Mock(bus=1, port_numbers=(2, 3), address=address)
        device.is_kernel_driver_active.return_value = False
        device.get_active_configuration.return_value = {
            (0, 0): [SimpleNamespace(bEndpointAddress=endpoint) for endpoint in endpoints],
        }
        return device

    def modules(self):
        core = Mock(USBError=OSError)
        util = Mock()
        return core, util

    def test_session_configures_dll_path_before_loading_pyusb(self):
        device = self.device()
        core, util = self.modules()
        events = []
        def import_module(name):
            events.append(name)
            return core if name == "usb.core" else util
        with patch.object(nuwriter, "configure_libusb_path", side_effect=lambda: events.append("path")), \
             patch.object(nuwriter.importlib, "import_module", side_effect=import_module):
            session = nuwriter.UsbSession(device, 10000)
            session.close()
        self.assertEqual(events, ["path", "usb.core", "usb.util"])

    def test_windows_session_keeps_existing_usb_configuration(self):
        device = self.device()
        core, util = self.modules()
        with patch.object(nuwriter.importlib, "import_module", side_effect=[core, util]):
            session = nuwriter.UsbSession(device, 10000)
            session.close()
        device.set_configuration.assert_not_called()
        util.claim_interface.assert_called_once_with(device, 0)

    def test_unconfigured_device_is_configured_once(self):
        device = self.device()
        configuration = device.get_active_configuration.return_value
        device.get_active_configuration.side_effect = [OSError("Configuration not set"), configuration]
        core, util = self.modules()
        with patch.object(nuwriter.importlib, "import_module", side_effect=[core, util]):
            session = nuwriter.UsbSession(device, 10000)
            session.close()
        device.set_configuration.assert_called_once()

    def test_busy_device_is_not_reconfigured(self):
        device = self.device()
        device.get_active_configuration.side_effect = OSError(16, "Resource busy")
        core, util = self.modules()
        with patch.object(nuwriter.importlib, "import_module", side_effect=[core, util]):
            with self.assertRaises(OSError):
                nuwriter.UsbSession(device, 10000)
        device.set_configuration.assert_not_called()
        util.dispose_resources.assert_called_once_with(device)

    def test_wrong_platform_endpoints_are_rejected_and_released(self):
        device = self.device((0x01, 0x81))
        core, util = self.modules()
        with patch.object(nuwriter.importlib, "import_module", side_effect=[core, util]):
            with self.assertRaisesRegex(nuwriter.NuWriterError, "endpoints"):
                nuwriter.UsbSession(device, 10000)
        device.write.assert_not_called()
        util.dispose_resources.assert_called_once_with(device)

    def test_reconnect_tracks_port_not_changed_device_address(self):
        first, replacement = self.device(address=3), self.device(address=7)
        core, util = self.modules()
        core.find.return_value = [replacement]
        with patch.object(nuwriter.importlib, "import_module", side_effect=[core, util]):
            session = nuwriter.UsbSession(first, 10000, trace=True)
            with patch.object(nuwriter.time, "sleep"):
                transport = session.reconnect()
            self.assertIs(transport.device, replacement)
            self.assertTrue(transport.trace)
            session.close()
        self.assertEqual(util.dispose_resources.call_count, 2)


class Ma35ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="MA35 offline ! ")
        self.root = Path(self.directory.name).resolve()
        self.image = self.root / "image.bin"
        self.image.write_bytes(bytes(range(250)) * 20)

    def tearDown(self):
        self.directory.cleanup()

    def config(self, mode="SPINOR", operation="program"):
        values = {"run": "read" if operation in {"read", "erase", "msc"} else "program", "image_num": "1",
                  "image0_type": "data", "image0_path": str(self.image), "image0_start_offset": "0x0",
                  "sdram_path": str(self.image), "exe_addr": "0x80000000", "option": "download",
                  "read_path": str(self.root / "readback.bin")}
        config = nuwriter.RunConfig(None, PROJECT_ROOT,
                                    settings={"RUN": {"chip": "ma35", "mode": mode}, mode: values,
                                              "DDR": {"ddr": "MA35D16F887C.bin"}}, chip="ma35")
        config.operation, config.initialize, config.compatible = operation, False, True
        config.byte_range, config.ma35_option = (0, len(self.image.read_bytes())), 0
        return config

    def info(self, pdid=4):
        values = dict.fromkeys(nuwriter.MA35_INFO_FIELDS, 0)
        values.update(nand_page_per_block=64, nand_page_size=2048, nand_block_count=1024, nand_spare_size=64,
                      spinand_page_per_block=64, spinand_page_size=2048, spinand_block_count=1024,
                      spinand_spare_size=64, emmc_blocks=0x1000000, sd_blocks=0x2000000, pdid=pdid)
        return values

    def test_ma35_native_resources_info_and_pdid_are_consistent(self):
        config = self.config()
        self.assertEqual(config.profile.out_endpoint, 1)
        self.assertEqual(config.profile.address_bits, 64)
        self.assertEqual(nuwriter.MA35_INFO_STRUCT.size, 84)
        self.assertNotEqual(nuwriter.MA35_INFO_STRUCT.format, nuwriter.NUC980_INFO_STRUCT.format)
        data, filename = nuwriter.load_ddr(config.ddr(), config.profile)
        self.assertEqual(len(data), 4528)
        self.assertEqual(filename, "xusb.bin")
        self.assertEqual(self.info()["pdid"], nuwriter.Ma35Protocol.expected_pdid(config))
        address, payload = nuwriter.load_xusb(config.xusb(filename), config.profile)
        self.assertEqual(address, 0x87000000)
        self.assertEqual(nuwriter.hashlib.sha256(payload).hexdigest(),
                         "92067eededef3136d65e4d83c55904bf8c71eff2983c193b6a4817596d0958e1")
        auto = self.config()
        auto.ini.set("DDR", "ddr", "ddr_auto.bin")
        self.assertEqual(nuwriter.Ma35Protocol.expected_pdid(auto), 0)
        self.assertEqual(len(nuwriter.load_ddr(auto.ddr(), auto.profile)[0]), 9128)
        for path in (PROJECT_ROOT / "sys_cfg" / "ma35").glob("*.bin"):
            self.assertGreater(len(nuwriter.load_ddr(path, config.profile)[0]), 0)
        with self.assertRaises(nuwriter.NuWriterError):
            nuwriter.Ma35Protocol.load_ddr(PROJECT_ROOT / "xusb" / "ma35" / "enc_ma35_nuwriter.bin")

    def test_ma35_native_attach_skips_final_firmware_ack_and_checks_pdid(self):
        config = self.config("SDRAM", "attach")
        transport = Mock(timeout=10000)
        reconnected = Mock(timeout=10000)
        info = self.info()
        reconnected.read.return_value = nuwriter.MA35_INFO_STRUCT.pack(*(info[name] for name in nuwriter.MA35_INFO_FIELDS))
        reconnect = Mock(return_value=reconnected)
        writer = nuwriter.create_writer(config, transport, reconnect)
        self.assertIsInstance(writer, nuwriter.Ma35Writer)
        self.assertEqual(writer.attach()["pdid"], 4)
        data = config.ddr().read_bytes()
        firmware = config.xusb("xusb.bin").read_bytes()
        writes = [call.args[0] for call in transport.write.call_args_list]
        self.assertEqual(writes[:3], [struct.pack("<II", len(data), 0x28030000), data,
                                    struct.pack("<II", len(firmware), 0x87000000)])
        self.assertEqual(b"".join(writes[3:]), firmware)
        expected = [len(data), nuwriter.ACK] + [4096] * ((len(firmware) - 1) // 4096)
        self.assertEqual([call.args[0] for call in transport.expect.call_args_list], expected)
        transport.read_word.assert_not_called()
        reconnected.set_raw_media.assert_called_once_with(5)
        self.assertEqual(len(reconnected.write.call_args.args[0]), 84)
        reconnected.read_word.assert_called_once_with()
        reconnect.assert_called_once_with()
        info["pdid"] = 13
        reconnected.read.return_value = nuwriter.MA35_INFO_STRUCT.pack(*(info[name] for name in nuwriter.MA35_INFO_FIELDS))
        with self.assertRaisesRegex(nuwriter.NuWriterError, "PDID mismatch"):
            writer.get_info()

    def test_ma35_write_verify_preserves_high_address_and_length_prefixes(self):
        config = self.config(operation="program_verify")
        data = self.image.read_bytes()
        transport = Mock(timeout=10000)
        transport.read_word.side_effect = [0, 4096, len(data) - 4096]
        transport.read.side_effect = [data[:4096], data[4096:]]
        writer = nuwriter.create_writer(config, transport)
        writer.program(0x100000000, data)
        writes = [call.args[0] for call in transport.write.call_args_list]
        self.assertEqual(writes[0], struct.pack("<QQII", 0x100000000, len(data), 2, 0))
        self.assertEqual(writes[1], struct.pack("<QQII", 0x100000000, len(data), 4, 0))
        self.assertEqual(writes[2:], [struct.pack("<I", 4096), struct.pack("<I", len(data) - 4096)])
        transport.send_chunks.assert_called_once_with(data)
        self.assertEqual([call.args[0] for call in transport.set_raw_media.call_args_list], [3, 3])

    def test_ma35_ram_download_matches_reference_without_extra_info_query(self):
        device = SimpleNamespace(bus=2, port_numbers=(4, 1, 4), address=7)
        transport = Mock(timeout=10000)
        transport.read.side_effect = AssertionError("RAM download must not introduce a storage INFO exchange")
        session = Mock(transport=transport)
        session_class = Mock(return_value=session)
        session_class.device_identity.side_effect = nuwriter.UsbSession.device_identity
        arguments = ["--chip", "ma35", "-w", "ddr", "0x80400000", str(self.image), "-o", "execute"]
        with (
            patch.object(nuwriter, "discover_devices", return_value=[device]),
            patch.object(nuwriter, "UsbSession", session_class),
            patch.object(nuwriter, "run_pre_attach_hook") as hook,
        ):
            self.assertEqual(nuwriter.main(arguments), 0)
        transport.set_raw_media.assert_called_once_with(0)
        transport.write.assert_called_once_with(struct.pack("<QQII", 0x80400000, self.image.stat().st_size, 2, 2))
        transport.expect.assert_called_once_with(nuwriter.ACK)
        transport.send_chunks.assert_called_once_with(self.image.read_bytes())
        transport.read_word.assert_called_once_with()
        hook.assert_not_called()
        session.close.assert_called_once_with()

    def test_ma35_msc_matches_reference_without_extra_info_query(self):
        device = SimpleNamespace(bus=2, port_numbers=(4, 1, 4), address=7)
        for media, wire_media in (("emmc", 2), ("sd", 7)):
            for option in (0, 6):
                with self.subTest(media=media, option=option):
                    output = io.StringIO()
                    transport = Mock(timeout=10000)
                    transport.read.side_effect = AssertionError("MSC must not introduce a storage INFO exchange")
                    session = Mock(transport=transport)
                    session_class = Mock(return_value=session)
                    session_class.device_identity.side_effect = nuwriter.UsbSession.device_identity
                    arguments = ["--chip", "ma35", "--device", "2:4.1.4", "-s", media, "0x0"]
                    if option:
                        arguments.extend(["-o", "eject"])
                    with (
                        patch.object(nuwriter, "discover_devices", return_value=[device]),
                        patch.object(nuwriter, "UsbSession", session_class),
                        patch.object(nuwriter, "run_pre_attach_hook") as hook,
                        patch.object(sys, "stdout", output),
                    ):
                        self.assertEqual(nuwriter.main(arguments), 0)
                    self.assertNotIn("Passed", output.getvalue())
                    self.assertIn("request acknowledged; host disk state is not verified", output.getvalue())
                    self.assertIn("eMMC" if wire_media == 2 else "SD", output.getvalue())
                    transport.set_raw_media.assert_called_once_with(wire_media)
                    transport.write.assert_called_once_with(struct.pack("<QQII", 0, 0, 5, option))
                    transport.expect.assert_called_once_with(nuwriter.ACK)
                    transport.read_word.assert_not_called()
                    transport.send_chunks.assert_not_called()
                    hook.assert_not_called()
                    session.close.assert_called_once_with()

    def test_ma35_program_timeouts_identify_each_transfer_stage(self):
        for method, stage in (("set_raw_media", "media selection"), ("write", "header transmission"),
                              ("expect", "header acknowledgement"), ("send_chunks", "data transfer"),
                              ("read_word", "completion acknowledgement")):
            with self.subTest(stage=stage):
                transport = Mock(timeout=10000)
                getattr(transport, method).side_effect = OSError(10060, "Operation timed out")
                writer = nuwriter.create_writer(self.config("SDRAM", "download"), transport)
                with self.assertRaisesRegex(nuwriter.NuWriterError, stage) as error:
                    writer.program(0x80400000, b"RAM", nuwriter.Ma35Protocol.EXECUTE)
                self.assertIn("0x80400000", str(error.exception))
                self.assertIn("10060", str(error.exception))
                self.assertLessEqual(transport.set_raw_media.call_count, 1)
                if method in {"set_raw_media", "write", "expect"}:
                    transport.send_chunks.assert_not_called()

    def test_ma35_read_trims_sd_padding_and_rejects_bad_transfer_lengths(self):
        config = self.config("SD", "read")
        config.byte_range = (0, 3)
        transport = Mock(timeout=10000)
        transport.read_word.return_value = 512
        transport.read.return_value = b"abc" + bytes(509)
        writer = nuwriter.create_writer(config, transport)
        writer.info = self.info()
        writer.read_flash()
        self.assertEqual((self.root / "readback.bin").read_bytes(), b"abc")
        self.assertEqual(transport.write.call_args.args[0], struct.pack("<I", 512))
        for count in (0, 65536):
            with self.subTest(count=count):
                transport.read_word.return_value = count
                with self.assertRaises(nuwriter.NuWriterError):
                    list(writer.receive(3))

    def test_ma35_erase_and_msc_use_native_actions(self):
        config = self.config(operation="erase")
        config.byte_range = (0x1000, 0x2000)
        transport = Mock(timeout=10000)
        transport.read_word.side_effect = [0, 50, 100]
        writer = nuwriter.create_writer(config, transport)
        writer.run([])
        self.assertEqual(transport.write.call_args_list[0].args[0], struct.pack("<QQII", 0x1000, 0x2000, 3, 0))
        config.mode, config.operation, config.byte_range, config.ma35_option = "SD", "msc", (512, 0), 6
        writer.run([])
        self.assertEqual(transport.write.call_args.args[0], struct.pack("<QQII", 512, 0, 5, 6))

    def test_ma35_transport_uses_endpoint_one(self):
        device = Mock()
        device.write.return_value = 3
        nuwriter.UsbTransport(device, out_endpoint=1).write(b"abc")
        device.write.assert_called_once_with(1, b"abc", timeout=10000)

    def test_ma35_pack_checks_all_ranges_before_first_write(self):
        config = self.config()
        data = nuwriter.Ma35Protocol.encode_pack([(0, 0, b"first"), (17, 0, b"misaligned")])
        prepared = nuwriter.PreparedImage(nuwriter.Image(self.image, 3, 0, 0), data, len(data))
        transport = Mock(timeout=10000)
        writer = nuwriter.create_writer(config, transport)
        with self.assertRaisesRegex(nuwriter.NuWriterError, "align"):
            writer.run([prepared])
        transport.write.assert_not_called()
        transport.set_raw_media.assert_not_called()

    def test_ma35_cli_checks_native_routes_without_hardware(self):
        output = str(self.root / "readback.bin")
        routes = [
            ["-a", "MA35D16F887C.bin"], ["-a", "ddr_auto.bin"],
            ["-w", "ddr", "0x80000000", str(self.image), "-o", "execute"],
            ["-w", "spinor", "0x100000000", str(self.image), "-o", "verify"],
            ["-r", "emmc", "0x100000000", "512", output], ["-r", "sd", "all", output],
            ["-r", "nand", "all", output, "-o", "withbad"],
            ["-e", "spinand", "all"], ["-e", "spinor", "4096", "4096"],
            ["-s", "emmc", "512", "-o", "eject"],
        ]
        with patch.object(nuwriter, "discover_devices", side_effect=AssertionError("USB forbidden")), \
             patch.object(nuwriter, "run_pre_attach_hook", side_effect=AssertionError("Reset forbidden")), \
             patch.object(nuwriter, "preflight", wraps=nuwriter.preflight) as validate:
            for arguments in routes:
                with self.subTest(arguments=arguments):
                    self.assertEqual(nuwriter.main(["--chip", "ma35"] + arguments + ["--check"]), 0)
                    self.assertEqual(validate.call_args.args[0].profile.name, "ma35")
            for arguments in (["-w", "otp", str(self.image)], ["-c", "secure.json"],
                              ["-w", "nand", "0", str(self.image), "-o", "raw"],
                              ["-w", "ddr", "0", str(self.image), "--dtb", str(self.image), "--dtb-addr", "4096"],
                              ["-a", "MA35D16F887C.bin", "-m"], ["-r", "spinor", "all", output]):
                with self.subTest(rejected=arguments):
                    self.assertEqual(nuwriter.main(["--chip", "ma35"] + arguments + ["--check"]), 1)
        self.assertFalse(Path(output).exists())

    def test_ma35_cli_generates_native_pack_with_tfa_and_high_offsets(self):
        path = self.root / "pack.json"
        output = self.root / "pack.bin"
        path.write_text(json.dumps({"image": [{"file": self.image.name, "offset": "0x100000000", "type": "tfa"}]}))
        arguments = ["--chip", "ma35", "-p", str(path), "--media", "emmc", "--output", str(output)]
        with patch.object(nuwriter, "discover_devices", side_effect=AssertionError("USB forbidden")):
            self.assertEqual(nuwriter.main(arguments + ["--check"]), 0)
            self.assertFalse(output.exists())
            self.assertEqual(nuwriter.main(arguments), 0)
        self.assertEqual(nuwriter.Ma35Protocol.decode_pack(output.read_bytes()),
                         [(0x100000000, 1, self.image.read_bytes())])
        path.write_text(json.dumps({"output": None, "image": [{"file": self.image.name, "type": 0}]}))
        self.assertEqual(nuwriter.main(["--chip", "ma35", "-p", str(path), "--check"]), 1)

    def test_ma35_public_helpers_share_native_64_bit_rules(self):
        output = self.root / "api-pack.bin"
        with patch.object(nuwriter, "discover_devices", side_effect=AssertionError("USB forbidden")):
            self.assertEqual(nuwriter.do_img_program("spinor", 0x100000000, self.image,
                                                    chip="ma35", check=True), 0)
            self.assertEqual(nuwriter.do_img_read("emmc", 0x100000000, self.root / "read.bin", length=512,
                                                 chip="ma35", check=True), 0)
            nuwriter.create_pack_file([{"file": self.image, "offset": "0x100000000", "type": "tfa"}],
                                      output, media="emmc", chip="ma35")
        self.assertEqual(nuwriter.Ma35Protocol.decode_pack(output.read_bytes()),
                         [(0x100000000, 1, self.image.read_bytes())])

    def test_ma35_pack_preserves_64_bit_offsets_without_changing_nuc990(self):
        images = [(0x100000000, 0, b"prepared MA35 data")]
        data = nuwriter.Ma35Protocol.encode_pack(images)
        self.assertEqual(nuwriter.Ma35Protocol.decode_pack(data), images)
        self.assertEqual(struct.unpack_from("<QQII", data, 16),
                         (len(images[0][2]), 0x100000000, 0, 0xFFFFFFFF))
        with self.assertRaises(ValueError):
            nuwriter.Nuc990Protocol.decode_pack(data)

    def test_ma35_request_keeps_64_bit_fields_and_native_actions(self):
        protocol = nuwriter.Ma35Protocol
        self.assertEqual(protocol.request(0x100000000, 0x200000000, protocol.WRITE),
                         struct.pack("<QQII", 0x100000000, 0x200000000, 2, 0))
        self.assertEqual(protocol.REQUEST.size, 24)
        self.assertEqual(protocol.request(0, 0, protocol.ERASE), struct.pack("<QQII", 0, 0, 3, 0))
        for values in ((-1, 1, protocol.WRITE), (0, 0, protocol.WRITE),
                       (0xFFFFFFFFFFFFFFFF, 2, protocol.READ), (0, 1, 99),
                       (0, 1, protocol.WRITE, 0x100000000)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                protocol.request(*values)


class Nuc990ProtocolTests(unittest.TestCase):
    def config(self, operation="attach"):
        settings = {"RUN": {"chip": "nuc990", "mode": "SDRAM"}, "DDR": {"ddr": "NUC990.ini"},
                    "SDRAM": {"sdram_path": "image.bin", "exe_addr": "0x8000", "option": "download"}}
        config = nuwriter.RunConfig(None, PROJECT_ROOT, settings=settings, chip="nuc990")
        config.operation = operation
        return config

    def test_nuc990_resources_are_native_and_ddr_pairs_are_preserved(self):
        profile = nuwriter.get_chip_profile(" NUC990 ")
        self.assertIsNone(profile.info_struct)
        self.assertEqual(profile.media, {"SDRAM": 0, "NAND": 1, "SD": 2, "SD1": 3, "SPINOR": 4, "SPINAND": 5})
        root = PROJECT_ROOT / "sys_cfg" / "nuc990"
        self.assertEqual({path.name for path in root.glob("*.ini")}, {"NUC990.ini", "NUC990_360MHz.ini"})
        for path in root.glob("*.ini"):
            data, filename = nuwriter.load_ddr(path, profile)
            expected = b"".join(struct.pack("<II", *(int(value, 0) for value in line.split("=")))
                                 for line in path.read_text().splitlines() if line.strip())
            self.assertEqual(data, expected)
            self.assertEqual(filename, "xusb.bin")
        firmware = PROJECT_ROOT / "xusb" / "nuc990" / "xusb.bin"
        self.assertEqual({path.name for path in firmware.parent.glob("*.bin")}, {"xusb.bin"})
        address, payload = nuwriter.load_xusb(firmware, profile)
        self.assertEqual(address, 0x01F00000)
        self.assertEqual(payload, firmware.read_bytes())
        self.assertEqual(nuwriter.hashlib.sha256(payload).hexdigest(),
                         "a53b6be35e2e1bea92bb69f30f17d5f7a8710bd44c94d1cb0b20620b511c73ad")
        with self.assertRaises(nuwriter.NuWriterError):
            nuwriter.load_xusb(PROJECT_ROOT / "xusb" / "nuc980" / "xusb128.bin", profile)
        with self.assertRaises(nuwriter.NuWriterError):
            nuwriter.load_ddr(PROJECT_ROOT / "sys_cfg" / "nuc970" / "NUC972DF62Y.ini", profile)

    def test_nuc990_writer_dispatch_and_native_attach(self):
        config = self.config()
        transport = Mock()
        transport.read_word.return_value = nuwriter.TRANSFER_SIZE
        reconnected = Mock()
        reconnect = Mock(return_value=reconnected)
        writer = nuwriter.create_writer(config, transport, reconnect)
        self.assertIsInstance(writer, nuwriter.Nuc990Writer)
        self.assertIsInstance(nuwriter.create_writer(fixture_config(), Mock()), nuwriter.NucWriter)
        self.assertEqual(writer.attach(), {})
        data, filename = nuwriter.load_ddr(config.ddr(), config.profile)
        firmware = config.xusb(filename).read_bytes()
        writes = [call.args[0] for call in transport.write.call_args_list]
        self.assertEqual(writes[:3], [struct.pack("<II", len(data), 0xBC000000), data,
                                    struct.pack("<II", len(firmware), 0x01F00000)])
        self.assertEqual(b"".join(writes[3:]), firmware)
        self.assertEqual([call.args[0] for call in transport.expect.call_args_list], [len(data), nuwriter.ACK])
        self.assertEqual(transport.read_word.call_count, (len(firmware) + 4095) // 4096)
        transport.set_type.assert_not_called()
        reconnect.assert_called_once_with()
        with self.assertRaises(nuwriter.NuWriterError):
            nuwriter.NucWriter(config, transport)

    def test_nuc990_bad_boot_ack_stops_before_reconnect(self):
        transport = Mock()
        transport.read_word.return_value = 0
        reconnect = Mock()
        with self.assertRaisesRegex(nuwriter.NuWriterError, "chunk ACK mismatch"):
            nuwriter.create_writer(self.config(), transport, reconnect).attach()
        reconnect.assert_not_called()

    def test_nuc990_cli_writes_native_pack_and_rejects_legacy_image_transforms(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "image.bin"
            image.write_bytes(b"prepared image")
            output = root / "pack.bin"
            config = root / "pack.json"
            document = {"chip": "nuc990", "mode": "spinor", "output": str(output),
                        "image": [{"file": str(image), "offset": "0x3000", "type": "data"}]}
            config.write_text(json.dumps(document))
            with patch.object(nuwriter, "discover_devices", side_effect=AssertionError("USB forbidden")):
                self.assertEqual(nuwriter.main(["--chip", "nuc990", "-p", str(config), "--check"]), 0)
                self.assertFalse(output.exists())
                self.assertEqual(nuwriter.main(["--chip", "nuc990", "-p", str(config)]), 0)
                self.assertEqual(nuwriter.Nuc990Protocol.decode_pack(output.read_bytes()),
                                 [(0x3000, 0, image.read_bytes())])
                for kind in ("env", "partition", "loader"):
                    document["image"][0]["type"] = kind
                    config.write_text(json.dumps(document))
                    self.assertEqual(nuwriter.main(["--chip", "nuc990", "-p", str(config), "--check"]), 1)

    def test_nuc990_ram_uses_direct_media_and_execute_option(self):
        for execute in (False, True):
            with self.subTest(execute=execute):
                transport = Mock()
                writer = nuwriter.create_writer(self.config("download"), transport)
                writer.run((b"RAM payload", 0x8000, execute, b"", 0))
                transport.set_raw_media.assert_called_once_with(0)
                transport.write.assert_called_once_with(struct.pack("<4I", 0x8000, 11, 1, 2 if execute else 0))
                transport.expect.assert_called_once_with(nuwriter.ACK)
                transport.send_chunks.assert_called_once_with(b"RAM payload")
                transport.read_word.assert_called_once_with()
        device = Mock()
        nuwriter.UsbTransport(device).set_raw_media(4)
        device.ctrl_transfer.assert_called_once_with(0x40, 0xB0, wValue=4, wIndex=0,
                                                     data_or_wLength=b"", timeout=10000)

    def test_nuc990_unverified_storage_is_blocked_before_hardware(self):
        with patch.object(nuwriter, "discover_devices") as discover, \
             patch.object(nuwriter, "run_pre_attach_hook") as hook, \
             patch.object(nuwriter, "UsbSession") as session:
            self.assertEqual(nuwriter.main(["--chip", "nuc990", "-e", "spinand", "all"]), 1)
            self.assertEqual(nuwriter.main(["--chip", "nuc990", "-e", "spinand", "all", "--check"]), 0)
            discover.assert_not_called()
            hook.assert_not_called()
            session.assert_not_called()
        config = self.config()
        config.mode = "SPINAND"
        transport = Mock()
        with self.assertRaisesRegex(nuwriter.NuWriterError, "76-byte"):
            nuwriter.create_writer(config, transport).get_info()
        transport.write.assert_not_called()
        with patch.object(nuwriter, "discover_devices", side_effect=AssertionError("USB forbidden")):
            self.assertEqual(nuwriter.main(["--chip", "nuc990", "-a", "NUC990.ini", "--check"]), 0)

    def test_nuc990_commands_have_the_native_layout(self):
        protocol = nuwriter.Nuc990Protocol
        self.assertEqual(protocol.request(0x3000, 0x1000, protocol.WRITE),
                         struct.pack("<4I", 0x3000, 0x1000, 1, 0))
        self.assertEqual(protocol.request(0, 0, protocol.ERASE), struct.pack("<4I", 0, 0, 2, 0))
        for values in ((0, 0, protocol.WRITE), (-1, 1, protocol.READ),
                       (0xFFFFFFFF, 2, protocol.READ), (0, 4, 99)):
            with self.subTest(values=values), self.assertRaises(ValueError):
                protocol.request(*values)

    def test_nuc990_pack_matches_the_native_container(self):
        images = [(0x3000, 0, b"native NUC990"), (0x10000, 0, bytes(range(17)))]
        data = nuwriter.Nuc990Protocol.encode_pack(images)
        self.assertEqual(data[:4], b" TVN")
        self.assertEqual(struct.unpack_from("<I", data, 4)[0], nuwriter.zlib.crc32(data[8:]))
        self.assertEqual(struct.unpack_from("<QQII", data, 16), (len(images[0][2]), 0x3000, 0, 0xFFFFFFFF))
        self.assertEqual(len(data) % 16, 0)
        self.assertEqual(nuwriter.Nuc990Protocol.decode_pack(data), images)
        for bad in (data[:-1], data + bytes(16), data[:40] + b"!" + data[41:], b"bad"):
            with self.subTest(data=bad[:16]), self.assertRaises(ValueError):
                nuwriter.Nuc990Protocol.decode_pack(bad)


class Nuc970ProtocolTests(unittest.TestCase):
    def nuc970_config(self, mode="SPINOR", operation="program", ddr="NUC972DF62Y.ini"):
        settings = {
            "RUN": {"chip": "nuc970", "mode": mode, "pack": "no", "all_device": "no"},
            "DDR": {"ddr": ddr},
            "SDRAM": {"sdram_path": "u-boot.bin", "exe_addr": "0x8000", "option": "download"},
            "SPINOR": {"run": operation, "image_num": "1", "image0_type": "data", "image0_path": "image.bin",
                       "image0_start_offset": "0x0", "image0_exe_addr": "0x0"},
            "NAND": {"run": operation, "image_num": "1", "image0_type": "data", "image0_path": "image.bin",
                     "image0_start_offset": "0x0", "image0_exe_addr": "0x0", "using_user_defined": "no"},
            "SD": {"run": operation, "image_num": "1", "image0_type": "data", "image0_path": "image.bin",
                   "image0_start_offset": "0x400", "image0_exe_addr": "0x0"},
        }
        return nuwriter.RunConfig(None, PROJECT_ROOT, settings=settings, chip="nuc970")

    def test_all_nuc980_sys_cfg_files_select_valid_nuc980_xusb_binaries(self):
        configs = sorted((PROJECT_ROOT / "sys_cfg" / "nuc980").glob("*.ini"))
        self.assertGreaterEqual(len(configs), 20)
        seen_xusb = set()
        for path in configs:
            with self.subTest(ini=path.name):
                data, xusb_name = nuwriter.load_ddr(path, nuwriter.NUC980_PROFILE)
                self.assertGreater(len(data), 0)
                self.assertEqual(len(data) % 8, 0)
                seen_xusb.add(xusb_name)
                address, payload = nuwriter.load_xusb(PROJECT_ROOT / "xusb" / "nuc980" / xusb_name)
                self.assertGreater(address, 0)
                self.assertGreater(len(payload), 0)
        self.assertGreaterEqual(len(seen_xusb), 3)
        for name in nuwriter.NUC980_PROFILE.xusb_names.values():
            address, payload = nuwriter.load_xusb(PROJECT_ROOT / "xusb" / "nuc980" / name)
            self.assertGreater(address, 0)
            self.assertGreater(len(payload), 0)

    def test_legacy_unprefixed_sys_cfg_and_key_cfg_paths_resolve_to_chip_subdirs(self):
        config980 = fixture_config()
        expected980 = (PROJECT_ROOT / "sys_cfg" / "nuc980" / "NUC980DK71YC.ini").resolve()
        self.assertEqual(nuwriter.ddr_input_path(config980, str(PROJECT_ROOT / "sys_cfg" / "NUC980DK71YC.ini")).resolve(), expected980)
        self.assertEqual(nuwriter.ddr_input_path(config980, "sys_cfg/NUC980DK71YC.ini").resolve(), expected980)
        config970 = self.nuc970_config()
        expected_key = (PROJECT_ROOT / "key_cfg" / "nuc970" / "key.dat").resolve()
        self.assertEqual(config970.resolve_key_path("key.dat").resolve(), expected_key)
        self.assertEqual(config970.resolve_key_path("key_cfg/key.dat").resolve(), expected_key)
        self.assertEqual(config970.resolve_key_path(str(PROJECT_ROOT / "key_cfg" / "key.dat")).resolve(), expected_key)

    def test_all_nuc970_sys_cfg_files_select_valid_nuc970_xusb_binaries(self):
        configs = sorted((PROJECT_ROOT / "sys_cfg" / "nuc970").glob("*.ini"))
        self.assertGreaterEqual(len(configs), 50)
        seen_xusb = set()
        for path in configs:
            with self.subTest(ini=path.name):
                data, xusb_name = nuwriter.load_ddr(path, nuwriter.NUC970_PROFILE)
                self.assertGreater(len(data), 0)
                self.assertEqual(len(data) % 8, 0)
                seen_xusb.add(xusb_name)
                address, payload = nuwriter.load_xusb(PROJECT_ROOT / "xusb" / "nuc970" / xusb_name)
                self.assertGreater(address, 0)
                self.assertGreater(len(payload), 0)
        self.assertEqual(seen_xusb, {"xusb16.bin", "xusb32.bin", "xusb64.bin", "xusb128.bin"})

    def test_chip_flag_is_mandatory_and_cross_chip_configs_are_rejected(self):
        with self.assertRaises(SystemExit) as raised:
            nuwriter.main(["-a", "NUC980DK71YC.ini", "--check"])
        self.assertEqual(raised.exception.code, 2)
        for bad in (["--list", "--chip", "nuc970"], ["--version", "--chip", "nuc980"]):
            with self.subTest(arguments=bad), self.assertRaises(SystemExit) as raised:
                nuwriter.main(bad)
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(nuwriter.main(["--chip", "nuc970", "-a", "NUC980DK71YC.ini", "--check"]), 1)
        self.assertEqual(nuwriter.main(["--chip", "nuc980", "-a", "NUC972DF62Y.ini", "--check"]), 1)
        self.assertEqual(nuwriter.main(["--chip", "nuc970", "-w", "spinand", "0", "image.bin", "--check"]), 1)
        self.assertEqual(nuwriter.main(["--chip", "nuc980", "-w", "mtp", "key_cfg/nuc970/key.dat",
                                        "--mtp-option", "aes", "--mtp-mode", "spinor", "--check"]), 1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "data.bin"
            image.write_bytes(b"abc")
            cfg = root / "pack.json"
            cfg.write_text(nuwriter.json.dumps({"chip": "nuc970", "mode": "spinor",
                                                "image": [{"file": str(image), "offset": "0", "type": "data"}]}))
            self.assertEqual(nuwriter.main(["--chip", "nuc980", "-p", str(cfg), "--check"]), 1)
            self.assertEqual(nuwriter.main(["--chip", "nuc970", "-p", str(cfg), "--check"]), 0)

    def test_nuc970_attach_and_get_info_use_44_byte_info_without_0x90_ack(self):
        config = self.nuc970_config(mode="NAND")
        info_reply = nuwriter.NUC970_INFO_STRUCT.pack(64, 2048, 256, 1023, 2, 64, 0, 0xEF4018, 204800, 1000, 3)
        transport = Mock()
        transport.read_word.return_value = 0
        transport.read.return_value = info_reply
        reconnected = Mock()
        reconnected.read.return_value = info_reply
        writer = nuwriter.NucWriter(config, transport, reconnect=lambda: reconnected)
        info = writer.attach()
        self.assertEqual(info["nand_block_count"], 1024)
        self.assertEqual(info["spi_id"], 0xEF4018)
        self.assertEqual(info["emmc_blocks"], 204800)
        self.assertEqual(info["mtp_number"], 3)
        reconnected.set_type.assert_called_once_with(10)
        reconnected.write.assert_called_once_with(config.user_info())
        self.assertEqual(len(config.user_info()), 44)
        reconnected.read.assert_called_once_with(44)
        reconnected.expect.assert_not_called()

    def test_nuc970_spinor_program_uses_burn_spi_progress_without_64k_batch_acks(self):
        config = self.nuc970_config(mode="SPINOR", operation="program")
        payload = b"\x5a" * 0x11000  # > 64 KiB to confirm no intermediate 64 KiB batch ACK is read
        prepared = nuwriter.PreparedImage(nuwriter.Image(Path("data.bin"), 0, 0, 0x10000), payload, len(payload))
        transport = Mock()
        transport.read_word.side_effect = [0x85, 50, 100]  # command ack + Burn_SPI progress 50, 100
        nuwriter.NucWriter(config, transport).program(prepared)
        self.assertEqual(transport.read_word.call_count, 3)
        self.assertEqual(transport.expect.call_count, 17)  # 17 * 4 KiB chunks

    def test_nuc970_spinor_read_always_reads_4096_byte_wire_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            out_path = Path(directory) / "read.bin"
            config = self.nuc970_config(mode="SPINOR", operation="read")
            config.compatible = True
            config.byte_range = (0, 128)
            config.ini.set("SPINOR", "read_path", str(out_path))
            transport = Mock()
            transport.read.return_value = b"N" * 128 + bytes(4096 - 128)
            nuwriter.NucWriter(config, transport).read_flash()
            transport.read.assert_called_once_with(4096, minimum=128)
            self.assertEqual(out_path.read_bytes(), b"N" * 128)

    def test_nuc970_spinor_pack_uses_16_byte_ibr_header_burn_spi_and_4096_verify(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            loader = root / "spl.bin"
            data = root / "kernel.bin"
            loader.write_bytes(b"L" * 100)
            data.write_bytes(b"D" * 200)
            pack_path = root / "nuc970_spinor.bin"
            nuwriter.create_pack_file(
                [{"file": loader, "type": "loader", "offset": "0x0", "exec_addr": "0x200", "ddr_ini": "NUC972DF62Y.ini"},
                 {"file": data, "type": "data", "offset": "0x100000"}],
                pack_path, media="spinor", chip="nuc970", resource_dir=PROJECT_ROOT,
            )
            blob = pack_path.read_bytes()
            children = nuwriter.parse_pack(blob, nuwriter.NUC970_PROFILE)
            self.assertEqual([c[2] for c in children], [2, 0])
            loader_payload = children[0][1]
            self.assertEqual(loader_payload[:4], b" TVN")
            self.assertEqual(struct.unpack_from("<III", loader_payload, 4), (0x200, 100, 0xFFFFFFFF))
            # DDR marker starts at offset 16 (not 32!)
            self.assertEqual(struct.unpack_from("<I", loader_payload, 16)[0], 0xAA55AA55)

            # Verify program_pack uses Burn_SPI (wait_progress -> 100 after each child)
            config = self.nuc970_config(mode="SPINOR", operation="program_verify")
            prepared = nuwriter.PreparedImage(nuwriter.Image(pack_path, 3, 0, 0), blob, len(blob))
            transport = Mock()
            transport.read_word.side_effect = [
                0x85,  # command ack
                16,    # pack head ack
                len(loader_payload),  # child 0 chunk ack
                100,   # child 0 Burn_SPI progress=100
                200,   # child 1 chunk ack
                100,   # child 1 Burn_SPI progress=100
            ]
            nuwriter.NucWriter(config, transport).program_pack(prepared)
            self.assertEqual(transport.read_word.call_count, 6)

            # Verify verify_pack reads fixed 4096-byte wire chunks and strips 16B header + DDR
            verify_transport = Mock()
            verify_transport.timeout = 10000
            verify_transport.read.side_effect = [
                b"L" * 100 + bytes(4096 - 100),
                b"D" * 200 + bytes(4096 - 200),
            ]
            nuwriter.NucWriter(config, verify_transport).verify_pack(prepared)
            self.assertEqual([call.args[0] for call in verify_transport.read.call_args_list], [4096, 4096])

    def test_nuc970_sd_loader_uses_16_byte_padding(self):
        with tempfile.TemporaryDirectory() as directory:
            loader = Path(directory) / "spl.bin"
            loader.write_bytes(b"S" * 64)
            config = self.nuc970_config(mode="SD", operation="program")
            prepared = nuwriter.prepare_image(config, nuwriter.Image(loader, 2, 0x200, 0x400))
            expected_ddr = nuwriter.formatted_ddr(config)
            self.assertEqual(prepared.init_size, len(expected_ddr))
            self.assertEqual(prepared.data, expected_ddr + b"S" * 64 + b"\xff" * 16)


class Nuc970CryptoMtpTests(unittest.TestCase):
    def test_aes_ecb_matches_nist_fips197_appendix_c_and_zero_pads(self):
        pt = bytes.fromhex("00112233445566778899aabbccddeeff")
        self.assertEqual(
            nuwriter.aes_ecb_encrypt(bytes.fromhex("000102030405060708090a0b0c0d0e0f"), pt),
            bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a"),
        )
        self.assertEqual(
            nuwriter.aes_ecb_encrypt(bytes.fromhex("000102030405060708090a0b0c0d0e0f1011121314151617"), pt),
            bytes.fromhex("dda97ca4864cdfe06eaf70a0ec0d7191"),
        )
        self.assertEqual(
            nuwriter.aes_ecb_encrypt(bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"), pt),
            bytes.fromhex("8ea2b7ca516745bfeafc49904b496089"),
        )
        padded = nuwriter.aes_ecb_encrypt(bytes.fromhex("000102030405060708090a0b0c0d0e0f"), b"\x00\x11")
        self.assertEqual(len(padded), 16)
        self.assertEqual(
            padded,
            nuwriter.aes_ecb_encrypt(bytes.fromhex("000102030405060708090a0b0c0d0e0f"), b"\x00\x11" + bytes(14)),
        )

    def test_key_dat_loader_parses_all_key_sizes_and_rejects_all_zero_key(self):
        bits, key_bytes = nuwriter.load_aes_key_file(PROJECT_ROOT / "key_cfg" / "nuc970" / "key.dat")
        self.assertEqual((bits, len(key_bytes)), (256, 32))
        self.assertEqual(struct.unpack_from("<I", key_bytes, 0)[0], 0x34125243)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            zero_key = root / "zero.dat"
            zero_key.write_text("128\n0x0\n0x0\n0x0\n0x0\n")
            with self.assertRaisesRegex(ValueError, "all zeros"):
                nuwriter.load_aes_key_file(zero_key)
            key128 = root / "k128.dat"
            key128.write_text("128\n0x03020100\n0x07060504\n0x0b0a0908\n0x0f0e0d0c\n")
            bits128, kb128 = nuwriter.load_aes_key_file(key128)
            self.assertEqual((bits128, kb128), (128, bytes(range(16))))

    def test_sha256_otp_key_word_swaps_each_32bit_word(self):
        import hashlib
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "app.bin"
            source.write_bytes(b"nuc970-secure-boot")
            digest = hashlib.sha256(b"nuc970-secure-boot").digest()
            otp_key = nuwriter.sha256_otp_key(source)
            self.assertEqual(len(otp_key), 32)
            for i in range(8):
                self.assertEqual(otp_key[i * 4:i * 4 + 4], digest[i * 4:i * 4 + 4][::-1])

    def test_nuc970_aes_encryption_encrypts_loader_body_but_keeps_ddr_plaintext(self):
        with tempfile.TemporaryDirectory() as directory:
            loader = Path(directory) / "spl.bin"
            loader.write_bytes(b"PLAIN_LOADER_12345")
            key_path = PROJECT_ROOT / "key_cfg" / "nuc970" / "key.dat"
            _, key_bytes = nuwriter.load_aes_key_file(key_path)
            expected_ct = nuwriter.aes_ecb_encrypt(key_bytes, b"PLAIN_LOADER_12345")
            settings = {
                "RUN": {"chip": "nuc970", "mode": "SPINOR", "pack": "no", "all_device": "no"},
                "DDR": {"ddr": "NUC972DF62Y.ini"},
                "SPINOR": {"run": "program", "image_num": "1", "image0_type": "loader",
                           "image0_path": str(loader), "image0_start_offset": "0",
                           "image0_exe_addr": "0x200", "image0_aes_key": str(key_path)},
            }
            config = nuwriter.RunConfig(None, PROJECT_ROOT, settings=settings, chip="nuc970")
            prepared = nuwriter.prepare_image(config, config.images[0])
            expected_ddr = nuwriter.formatted_ddr(config)
            self.assertEqual(prepared.init_size, len(expected_ddr))
            self.assertEqual(prepared.file_length, len(expected_ct))
            self.assertEqual(prepared.data, expected_ddr + expected_ct)

    def test_nuc970_standalone_mtp_program_protocol_and_error_codes(self):
        key_path = PROJECT_ROOT / "key_cfg" / "nuc970" / "key.dat"
        settings = {
            "RUN": {"chip": "nuc970", "mode": "MTP", "pack": "no", "all_device": "no"},
            "MTP": {"run": "program", "path": str(key_path), "option": "aes",
                    "mode": "spinor", "encrypt": "yes", "lock": "no"},
        }
        config = nuwriter.RunConfig(None, PROJECT_ROOT, settings=settings, chip="nuc970")
        config.initialize = False
        prepared = nuwriter.preflight(config)
        self.assertEqual(len(prepared["head"]), 44)
        mode, opt_byte, lock_byte, key_len = struct.unpack_from("<3B5xI", prepared["head"])
        self.assertEqual((mode, opt_byte, lock_byte, key_len), (3, 0x0D, 0, 32))

        transport = Mock()
        transport.read_word.return_value = nuwriter.MTP_KEY_SUCCESS
        nuwriter.NucWriter(config, transport).run(prepared)
        transport.set_type.assert_called_once_with(9)
        transport.write.assert_called_once_with(prepared["head"])

        # Already locked error
        locked_transport = Mock()
        locked_transport.read_word.return_value = nuwriter.MTP_LOCK_KEY
        with self.assertRaisesRegex(nuwriter.NuWriterError, "already locked"):
            nuwriter.NucWriter(config, locked_transport).run(prepared)

        # Lock enabled expects MTP_LOCK_SUCCESS (0x84)
        settings["MTP"]["lock"] = "yes"
        lock_config = nuwriter.RunConfig(None, PROJECT_ROOT, settings=settings, chip="nuc970")
        lock_config.initialize = False
        lock_prepared = nuwriter.preflight(lock_config)
        lock_transport = Mock()
        lock_transport.read_word.return_value = nuwriter.MTP_LOCK_SUCCESS
        nuwriter.NucWriter(lock_config, lock_transport).run(lock_prepared)

        # Public API routing
        with patch.object(nuwriter, "main", return_value=0) as main:
            nuwriter.do_mtp_program(str(key_path), "aes", "spinor", chip="nuc970", mtp_lock=True)
        main.assert_called_once_with(["-w", "mtp", str(key_path), "--mtp-lock", "--chip", "nuc970",
                                      "--mtp-option", "aes", "--mtp-mode", "spinor"])

    def test_nuc970_pack_with_pmtp_and_aes_encrypted_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            loader = root / "spl.bin"
            loader.write_bytes(b"ENCRYPTED_SPL")
            key_path = PROJECT_ROOT / "key_cfg" / "nuc970" / "key.dat"
            pack_path = root / "secure.bin"
            nuwriter.create_pack_file(
                [{"file": loader, "type": "loader", "offset": "0x0", "exec_addr": "0x200",
                  "ddr_ini": "NUC972DF62Y.ini", "aes_key": key_path},
                 {"file": key_path, "type": "mtp", "mtp_option": "aes", "mtp_mode": "spinor",
                  "mtp_encrypt": True, "mtp_lock": True}],
                pack_path, media="spinor", chip="nuc970", resource_dir=PROJECT_ROOT,
            )
            blob = pack_path.read_bytes()
            children = nuwriter.parse_pack(blob, nuwriter.NUC970_PROFILE)
            self.assertEqual([c[2] for c in children], [2, 15])
            mtp_header, mtp_payload, mtp_kind = children[1]
            mtp_len, mtp_flags, _, _ = struct.unpack("<4I", mtp_header)
            self.assertEqual(mtp_len, 32)
            # mode=3, option=0, encrypt=0 (enabled), lock=1 -> 0x1003
            self.assertEqual(mtp_flags, 0x1003)
            _, expected_key = nuwriter.load_aes_key_file(key_path)
            self.assertEqual(mtp_payload, expected_key)
            # Verify pack_verify skips PMTP child and verifies encrypted loader payload
            config = Nuc970ProtocolTests().nuc970_config(mode="SPINOR", operation="program_verify")
            prepared = nuwriter.PreparedImage(nuwriter.Image(pack_path, 3, 0, 0), blob, len(blob))
            expected_ct = nuwriter.aes_ecb_encrypt(expected_key, b"ENCRYPTED_SPL")
            verify_transport = Mock()
            verify_transport.timeout = 10000
            verify_transport.read.return_value = expected_ct + bytes(4096 - len(expected_ct))
            nuwriter.NucWriter(config, verify_transport).verify_pack(prepared)
            verify_transport.read.assert_called_once_with(4096, timeout=10000)


if __name__ == "__main__":
    unittest.main()