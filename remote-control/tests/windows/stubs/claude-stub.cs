// Stand-in for claude.exe in the Windows tests. Never contacts anything.
// CLAUDE_STUB_VERSION   version printed by --version (default 2.1.300)
// CLAUDE_STUB_MODE      what `remote-control` does: ok (prints a line, then waits until killed),
//                       untrusted / noanswer / keyauth (prints the real error text, exits 1)
// CLAUDE_STUB_ARGS_FILE if set, each run appends its arguments there, one JSON array per line
using System;
using System.IO;
using System.Linq;
using System.Threading;

public static class ClaudeStub {
  public static int Main(string[] args) {
    string argsFile = Environment.GetEnvironmentVariable("CLAUDE_STUB_ARGS_FILE");
    if (!String.IsNullOrEmpty(argsFile)) {
      string json = "[" + String.Join(",", args.Select(a => "\"" + a.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"")) + "]";
      File.AppendAllText(argsFile, json + Environment.NewLine);
    }
    if (args.Length > 0 && args[0] == "--version") {
      Console.WriteLine((Environment.GetEnvironmentVariable("CLAUDE_STUB_VERSION") ?? "2.1.300") + " (Claude Code)");
      return 0;
    }
    if (args.Length > 0 && args[0] == "remote-control") {
      string mode = Environment.GetEnvironmentVariable("CLAUDE_STUB_MODE") ?? "ok";
      switch (mode) {
        case "untrusted":
          Console.Error.WriteLine("Error: Workspace not trusted. Please run `claude` in " + Environment.CurrentDirectory + " first to review and accept the workspace trust dialog.");
          return 1;
        case "noanswer":
          Console.Error.WriteLine("Remote Control did not start: \"Enable Remote Control?\" got no answer. Run `claude remote-control` at a terminal and answer y once; it won't ask again.");
          return 1;
        case "keyauth":
          Console.Error.WriteLine("Remote Control requires claude.ai subscription auth. ANTHROPIC_API_KEY is set, so this session is using API-key auth.");
          return 1;
        default:
          Console.WriteLine("stub: Remote Control server ready in " + Environment.CurrentDirectory);
          Console.Out.Flush();
          Thread.Sleep(Timeout.Infinite);
          return 0;
      }
    }
    return 0;
  }
}
