"""Exercise the sourced Bash helpers with a PATH that cannot reach a browser."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

BROWSER = Path(__file__).resolve().parents[2] / "social/shorts/browser"
YOUTUBE = 'source catalog/social/shorts/browser/youtube.sh'
ALL = 'source catalog/social/shorts/browser/x.sh && source catalog/social/shorts/browser/tiktok.sh'
START = "mini-browser start peak-mind-social"
ATTACH = "pm-shorts http://127.0.0.1:9338"

AXI = r"""
echo "$CHROME_DEVTOOLS_AXI_SESSION $CHROME_DEVTOOLS_AXI_BROWSER_URL $1" >> calls
case "$1" in
  snapshot)
    echo 'g1:2 button "Select files"'
    echo 'g1:3 button "Add photos or video"'
    echo 'g1:4 button "Select video"'
    if [[ -f selected ]]; then
      echo 'g2:1 textbox "Add a title"'
      echo 'g2:2 slider "video time scrubber"'
    fi ;;
  upload)
    echo "pick $# $2 $3" >> calls
    case "$UPLOAD" in
      fail) exit 1 ;;
      silent) exit 0 ;;
      *) : > selected ;;
    esac ;;
  eval)
    if [[ "$2" == *Uploaded* ]]; then
      [[ -f selected ]] && echo 'result: "true"'
    else
      echo "result: \"$SAFE\""
    fi ;;
esac
"""


class BrowserTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="shorts test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for tool in ("grep", "head", "sed", "tail"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        (self.root / "catalog/social/shorts").mkdir(parents=True)
        (self.root / "catalog/social/shorts/browser").symlink_to(BROWSER)
        self.stub("mini-browser", 'echo "mini-browser $*" >> calls\nexit "$START_STATUS"')
        self.stub("chrome-devtools-axi", AXI)
        self.stub("node", r"""
echo "node $# $1 $2 $3 $4 $5" >> calls
[[ "$CDP" == fail ]] && exit 1
[[ "$CDP" == silent ]] || : > selected
""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

    def shell(self, script, **settings):
        (self.root / "calls").write_text("")
        (self.root / "selected").unlink(missing_ok=True)
        # Poll once per wait.
        result = subprocess.run(
            ["/bin/bash", "-c", "seq(){ echo 1; }\n" + script],
            cwd=self.root, capture_output=True, text=True, timeout=10,
            env={"PATH": str(self.bin), "HOME": str(self.root), "START_STATUS": "0",
                 "SAFE": "true", "CHROME_DEVTOOLS_AXI_AUTO_CONNECT": "1", **settings},
        )
        self.calls = (self.root / "calls").read_text().splitlines()
        return result

    def test_start_then_attach_once(self):
        for source in (YOUTUBE, ALL):
            with self.subTest(source=source):
                result = self.shell(source + ' && $A pages && [[ $CHROME_DEVTOOLS_AXI_AUTO_CONNECT != 1 ]]')
                self.assertEqual(self.calls, [START, ATTACH + " pages"])
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_launcher(self):
        (self.bin / "mini-browser").unlink()
        result = self.shell(ALL + " && $A pages")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mini-browser", result.stderr)
        self.assertEqual(self.calls, [])

    def test_failed_start(self):
        result = self.shell(ALL + " && $A pages", START_STATUS="2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mini-browser start", result.stderr)
        self.assertEqual(self.calls, [START])

    uploads = (
        ('upload_new "clip one.mp4"', 2, "clip one.mp4", "https://studio.youtube.com/channel/"),
        ("xpost 2", 3, ".upload-tmp/x-02.mp4", "https://x.com/compose/post"),
        ("tprep 2", 4, ".upload-tmp/yt-02.mp4", "https://www.tiktok.com/tiktokstudio/upload"),
    )

    def upload(self, command, **settings):
        # Exit successfully at the first caption call without filling a form.
        return self.shell(ALL + """ || exit 1
xtype(){ echo caption; exit 0; }
tcap(){ echo caption; exit 0; }
""" + command, **settings)

    def test_direct_selection(self):
        for command, ref, path, _ in self.uploads:
            with self.subTest(command=command):
                result = self.upload(command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"pick 3 @g1:{ref} {self.root}/{path}", self.calls)
                self.assertFalse(any(c.startswith("node ") for c in self.calls))
                self.assertEqual(self.calls[0], START)

    def test_fallback_after_error_or_missing_confirmation(self):
        for command, ref, path, page in self.uploads:
            for mode in ("fail", "silent"):
                with self.subTest(command=command, mode=mode):
                    result = self.upload(command, UPLOAD=mode)
                    picks = [c for c in self.calls if c.startswith(("pick ", "node "))]
                    self.assertEqual(len(picks), 2, self.calls)
                    self.assertEqual(picks[0], f"pick 3 @g1:{ref} {self.root}/{path}")
                    self.assertTrue(picks[1].startswith(f"node 5 catalog/scripts/cdp_set_file_input.mjs 9338 {page}"))
                    selector = "[role=dialog] input[type=file]" if ref == 3 else "input[type=file]"
                    self.assertTrue(picks[1].endswith(f" {selector} {self.root}/{path}"))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if ref != 2:
                        self.assertIn("caption", result.stdout)

    def test_unsafe_target_or_failed_fallback_stops(self):
        for command, _, _, _ in self.uploads:
            for safe, cdp in (("false", ""), ("true", "fail"), ("true", "silent")):
                with self.subTest(command=command, safe=safe, cdp=cdp):
                    result = self.upload(command, UPLOAD="fail", SAFE=safe, CDP=cdp)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("caption", result.stdout)
                    self.assertIn(ATTACH + " eval", self.calls)
                    self.assertEqual(sum(c.startswith("node ") for c in self.calls), int(safe == "true"))
