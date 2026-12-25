// Tiny native-console-entry launcher; no shell, network, registry or service actions.
using System;
using System.Diagnostics;
using System.IO;
using System.Text;

internal static class DotTaskLauncher {
    // Encode one argument for the Windows CommandLineToArgvW parsing convention.
    // Always quote, including trailing backslashes and literal double quotes.
    private static string Quote(string value) {
        var result = new StringBuilder("\""); int slashes=0;
        foreach(char c in value) {
            if(c=='\\') { slashes++; continue; }
            if(c=='"') { result.Append('\\',slashes*2+1); result.Append('"'); }
            else { result.Append('\\',slashes); result.Append(c); }
            slashes=0;
        }
        result.Append('\\',slashes*2); result.Append('"'); return result.ToString();
    }
    private static int Main(string[] args) {
        try {
            string root=AppDomain.CurrentDomain.BaseDirectory;
            string python=File.ReadAllText(Path.Combine(root,"python-path.txt"),Encoding.UTF8).Trim();
            string script=Path.Combine(root,"dot_task.py");
            if(!Path.IsPathRooted(python) || !File.Exists(python) || !File.Exists(script)) {
                Console.Error.WriteLine("dot-task: installation incomplete. Rerun Install-DotTask.ps1.");return 1;
            }
            var command=new StringBuilder("-B ");command.Append(Quote(script));
            foreach(string a in args) {command.Append(' ');command.Append(Quote(a));}
            var info=new ProcessStartInfo(python,command.ToString());
            info.UseShellExecute=false;
            info.WorkingDirectory=Environment.CurrentDirectory;
            info.EnvironmentVariables["PYTHONUTF8"]="1";
            info.EnvironmentVariables["PYTHONIOENCODING"]="utf-8";
            using(var child=Process.Start(info)) {child.WaitForExit();return child.ExitCode;}
        } catch(Exception) {
            Console.Error.WriteLine("dot-task: cannot start installed Python CLI.");return 1;
        }
    }
}
