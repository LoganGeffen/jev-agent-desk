using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;


class VoiceJob : IDisposable {
    [StructLayout(LayoutKind.Sequential)] struct BasicLimit { public long ProcessTime, JobTime; public uint Flags; public UIntPtr MinWorkingSet, MaxWorkingSet; public uint ActiveProcessLimit; public UIntPtr Affinity; public uint PriorityClass, SchedulingClass; }
    [StructLayout(LayoutKind.Sequential)] struct IoCounts { public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes; }
    [StructLayout(LayoutKind.Sequential)] struct Limits { public BasicLimit Basic; public IoCounts Io; public UIntPtr ProcessMemory, JobMemory, PeakProcessMemory, PeakJobMemory; }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)] static extern IntPtr CreateJobObject(IntPtr attributes, string name);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job, int kind, ref Limits limits, uint size);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    IntPtr handle;
    public VoiceJob() {
        handle=CreateJobObject(IntPtr.Zero,null);
        if(handle==IntPtr.Zero) throw new System.ComponentModel.Win32Exception();
        var limits=new Limits(); limits.Basic.Flags=0x2000;
        if(!SetInformationJobObject(handle,9,ref limits,(uint)Marshal.SizeOf(limits))) { Dispose(); throw new System.ComponentModel.Win32Exception(); }
    }
    public void Assign(Process process) { if(!AssignProcessToJobObject(handle,process.Handle)) { process.Kill(); throw new System.ComponentModel.Win32Exception(); } }
    public void Dispose() { if(handle!=IntPtr.Zero) { CloseHandle(handle); handle=IntPtr.Zero; } }
    public static int Test() {
        var job=new VoiceJob();
        var start=new ProcessStartInfo(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System),"cmd.exe"),"/c ping -n 30 127.0.0.1") { UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true };
        using(var child=Process.Start(start)) { job.Assign(child); Thread.Sleep(150); job.Dispose(); if(!child.WaitForExit(3000)) return 1; }
        Console.WriteLine("PASS: closing voice job terminates owned child process"); return 0;
    }
}

class FreshPressGate {
    bool armed;
    public bool Held(bool pressed) {
        if (!pressed) armed = true;
        return armed && pressed;
    }
}

class AudioGate {
    public bool HostMuted = true;
    public bool SpeakerSuppressed;
    public bool LocalSpeakerSuppressed;
    public bool Suppressed { get { return SpeakerSuppressed || LocalSpeakerSuppressed; } }
    public bool Muted(bool held) { return HostMuted || !held; }
}

class VoicePushToTalk {
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int key);
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
    static volatile bool buttonHeld, panelReady, microphoneOpen, localSpeakerSuppressed, playbackSuppressed;
    static readonly FreshPressGate pressGate = new FreshPressGate();
    static Form panel;
    static Thread panelThread;

    static byte[] ReadFrame(Stream stream) {
        byte[] header = new byte[4];
        int first = stream.ReadByte();
        if (first < 0) return null;
        header[0] = (byte)first;
        ReadExact(stream, header, 1, 3);
        int length = (header[0] << 24) | (header[1] << 16) | (header[2] << 8) | header[3];
        if (length < 0 || length > 131072) throw new InvalidDataException();
        byte[] body = new byte[length];
        ReadExact(stream, body, 0, length);
        return body;
    }
    static void ReadExact(Stream stream, byte[] bytes, int offset, int length) {
        while (length > 0) {
            int n = stream.Read(bytes, offset, length);
            if (n == 0) throw new EndOfStreamException();
            offset += n; length -= n;
        }
    }
    static void WriteFrame(Stream stream, byte[] body) {
        int n = body.Length;
        byte[] header = { (byte)(n >> 24), (byte)(n >> 16), (byte)(n >> 8), (byte)n };
        stream.Write(header, 0, 4); stream.Write(body, 0, n); stream.Flush();
    }
    static Dictionary<string, object> Decode(byte[] body) {
        return Json.Deserialize<Dictionary<string, object>>(Encoding.UTF8.GetString(body));
    }
    static byte[] Encode(object value) { return Encoding.UTF8.GetBytes(Json.Serialize(value)); }
    static byte[] Exchange(Process child, byte[] request) {
        WriteFrame(child.StandardInput.BaseStream, request);
        byte[] response = ReadFrame(child.StandardOutput.BaseStream);
        if (response == null) throw new EndOfStreamException();
        return response;
    }
    static byte[] Controls(bool muted, bool suppressed) {
        return Encode(new { type = "setAudioControls", controls = new { microphoneMuted = muted, speakerSuppressed = suppressed } });
    }
    static bool Held() {
        if (!panelReady) return false;
        bool pressed = buttonHeld || (GetAsyncKeyState(0x79) & 0x8000) != 0;
        return pressGate.Held(pressed);
    }
    static void ReleaseHold(object sender, EventArgs e) { buttonHeld = false; }
    static void StartPanel() {
        panelThread = new Thread(delegate() {
            using (var form = new Form()) {
                panel = form;
                form.Text = "Codex voice";
                form.ClientSize = new Size(310, 158);
                form.FormBorderStyle = FormBorderStyle.FixedToolWindow;
                form.ControlBox = false;
                form.TopMost = true;
                form.StartPosition = FormStartPosition.Manual;
                Rectangle area = Screen.PrimaryScreen.WorkingArea;
                form.Location = new Point(area.Right - form.Width - 20, area.Bottom - form.Height - 20);
                var button = new Button { Text = "Hold to talk", Location = new Point(12, 10), Size = new Size(286, 52), Font = new Font("Segoe UI", 12) };
                var label = new Label { Text = "Microphone off · Hold F10 or the button", Location = new Point(12, 74), AutoSize = true };
                button.MouseDown += delegate(object sender, MouseEventArgs e) { if (e.Button == MouseButtons.Left) buttonHeld = true; };
                button.MouseUp += ReleaseHold;
                button.LostFocus += ReleaseHold;
                button.MouseCaptureChanged += delegate { buttonHeld = false; };
                button.MouseLeave += delegate { buttonHeld = false; };
                button.KeyDown += delegate(object sender, KeyEventArgs e) { if (e.KeyCode == Keys.Space) { buttonHeld = true; e.SuppressKeyPress = true; } };
                button.KeyUp += delegate { buttonHeld = false; };
                form.Deactivate += delegate { buttonHeld = false; };
                form.FormClosed += delegate { buttonHeld = false; panelReady = false; };
                var playback = new Button { Text = "Stop replies", Location = new Point(12, 100), Size = new Size(286, 40) };
                playback.Click += delegate { localSpeakerSuppressed = !localSpeakerSuppressed; };
                form.Controls.Add(button); form.Controls.Add(label); form.Controls.Add(playback);
                using (var timer = new System.Windows.Forms.Timer { Interval = 40 }) {
                    timer.Tick += delegate { playback.Text = localSpeakerSuppressed ? "Resume replies" : (playbackSuppressed ? "Replies stopped by host" : "Stop replies"); label.Text = microphoneOpen ? "Talking · Release to mute" : (Held() ? "Microphone muted in Codex" : "Microphone off · Hold F10 or the button"); };
                    form.Shown += delegate { panelReady = true; timer.Start(); };
                    Application.Run(form);
                }
            }
        });
        panelThread.SetApartmentState(ApartmentState.STA);
        panelThread.IsBackground = true;
        panelThread.Start();
    }
    static int SelfTest() {
        using (var button = new Button()) {
            button.LostFocus += ReleaseHold;
            buttonHeld = true;
            typeof(Control).GetMethod("OnLostFocus", System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)
                .Invoke(button, new object[] { EventArgs.Empty });
            if (buttonHeld) return 13;
        }
        var press = new FreshPressGate();
        if (press.Held(true) || press.Held(true)) return 10;
        if (press.Held(false) || !press.Held(true) || press.Held(false)) return 11;
        for (int i = 0; i < 100; i++) if (!press.Held(true)) return 14;
        if (press.Held(false) || press.Held(false) || !press.Held(true)) return 15;
        var replacement = new FreshPressGate();
        if (replacement.Held(true)) return 12;
        var gate = new AudioGate();
        if (!gate.Muted(false) || !gate.Muted(true)) return 1;
        gate.HostMuted = false;
        if (!gate.Muted(false) || gate.Muted(true)) return 2;
        gate.SpeakerSuppressed = true;
        if (gate.Muted(true) || !gate.SpeakerSuppressed) return 3;
        gate.HostMuted = true;
        if (!gate.Muted(true)) return 4;
        gate.HostMuted = false;
        gate.SpeakerSuppressed = false;
        gate.LocalSpeakerSuppressed = true;
        if (!gate.Suppressed || gate.Muted(true)) return 7;
        gate.SpeakerSuppressed = false;
        if (!gate.Suppressed) return 8;
        gate.LocalSpeakerSuppressed = false;
        gate.SpeakerSuppressed = true;
        if (!gate.Suppressed) return 9;
        var frame = Controls(true, true);
        using (var stream = new MemoryStream()) {
            WriteFrame(stream, frame); WriteFrame(stream, Encode(new { type = "inspectAudio" }));
            stream.Position = 0;
            var controls = (Dictionary<string, object>)Decode(ReadFrame(stream))["controls"];
            if (!(bool)controls["microphoneMuted"] || !(bool)controls["speakerSuppressed"]) return 5;
            if ((string)Decode(ReadFrame(stream))["type"] != "inspectAudio" || ReadFrame(stream) != null) return 6;
        }
        Console.WriteLine("PASS: release mutes; host mute wins; speaker control independent; framed protocol preserved");
        return 0;
    }
    static int Main(string[] args) {
        if (args.Length == 1 && args[0] == "--self-test") return SelfTest();
        if (args.Length == 1 && args[0] == "--job-self-test") return VoiceJob.Test();
        if (args.Length > 1 || (args.Length == 1 && args[0] != "--build-commit")) return 2;
        string helper = @"C:\Users\logan\AppData\Local\CodexVoiceBridge\browser-runtime\venv\Scripts\python.exe";
        string script = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "voice_browser.py");
        var start = new ProcessStartInfo(helper, "\"" + script + "\"" + (args.Length == 1 ? " " + args[0] : "")) {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
            RedirectStandardOutput = true, RedirectStandardError = true
        };
        foreach (string key in new[] { "GST_PLUGIN_PATH", "GST_PLUGIN_PATH_1_0", "GST_PLUGIN_SYSTEM_PATH", "GST_PLUGIN_SYSTEM_PATH_1_0" }) start.EnvironmentVariables[key] = "";
        start.EnvironmentVariables["GST_REGISTRY"] = "NUL";
        start.EnvironmentVariables["GST_REGISTRY_UPDATE"] = "no";
        start.EnvironmentVariables["GST_REGISTRY_FORK"] = "no";
        using (var job = new VoiceJob())
        using (Process child = Process.Start(start)) {
            job.Assign(child);
            Task stderrDrain = child.StandardError.BaseStream.CopyToAsync(Console.OpenStandardError());
            if (args.Length == 1) { child.StandardOutput.BaseStream.CopyTo(Console.OpenStandardOutput()); child.WaitForExit(); return child.ExitCode; }
            var requests = new BlockingCollection<byte[]>(8);
            Task.Run(delegate {
                try { byte[] frame; while ((frame = ReadFrame(Console.OpenStandardInput())) != null) requests.Add(frame); }
                catch (Exception) { }
                finally { requests.CompleteAdding(); }
            });
            var gate = new AudioGate();
            bool devices = false, appliedMuted = true, appliedSuppressed = true;
            try {
                while (!requests.IsCompleted) {
                    byte[] request;
                    bool present = requests.TryTake(out request, 20);
                    gate.LocalSpeakerSuppressed = localSpeakerSuppressed;
                    bool muted = gate.Muted(Held());
                    if (devices && (muted != appliedMuted || gate.Suppressed != appliedSuppressed)) {
                        var ack = Decode(Exchange(child, Controls(muted, gate.Suppressed)));
                        if ((string)ack["type"] != "audioControlsApplied") throw new InvalidDataException();
                        appliedMuted = muted; appliedSuppressed = gate.Suppressed; microphoneOpen = !muted; playbackSuppressed = appliedSuppressed;
                    }
                    if (!present) continue;
                    var message = Decode(request);
                    string type = (string)message["type"];
                    if (type == "setAudioControls") {
                        var controls = (Dictionary<string, object>)message["controls"];
                        gate.HostMuted = (bool)controls["microphoneMuted"];
                        gate.SpeakerSuppressed = (bool)controls["speakerSuppressed"];
                        appliedMuted = gate.Muted(Held()); appliedSuppressed = gate.Suppressed;
                        request = Controls(appliedMuted, appliedSuppressed);
                    }
                    byte[] response = Exchange(child, request);
                    if (type == "setAudioControls") { microphoneOpen = !appliedMuted; playbackSuppressed = appliedSuppressed; }
                    if (type == "openDevices" && (string)Decode(response)["type"] == "devicesOpened") {
                        devices = true;
                        var ack = Decode(Exchange(child, Controls(true, gate.Suppressed)));
                        if ((string)ack["type"] != "audioControlsApplied") throw new InvalidDataException();
                        appliedMuted = true; appliedSuppressed = gate.Suppressed;
                        StartPanel();
                    }
                    WriteFrame(Console.OpenStandardOutput(), response);
                    if (type == "close") break;
                }
                return 0;
            } catch (Exception error) {
                Console.Error.WriteLine("Windows voice control failed: " + error.GetType().Name);
                return 23;
            } finally {
                buttonHeld = false; panelReady = false; microphoneOpen = false;
                if (panel != null && panel.IsHandleCreated) {
                    try { panel.BeginInvoke(new Action(delegate { panel.Close(); })); } catch (InvalidOperationException) { }
                }
                child.StandardInput.Close();
                if (!child.WaitForExit(3000)) child.Kill();
                stderrDrain.Wait(1000);
            }
        }
    }
}
