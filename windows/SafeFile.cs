// No path-based deletion: pin every parent, inspect and delete the same file handle.
// https://learn.microsoft.com/windows/win32/api/fileapi/nf-fileapi-createfilew
// https://learn.microsoft.com/windows/win32/api/fileapi/nf-fileapi-setfileinformationbyhandle
using System;
using System.IO;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace AutoCleaner {
    public static class SafeFile {
        [StructLayout(LayoutKind.Sequential)] struct Info {
            public uint Attributes;
            public System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write;
            public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
        }
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern SafeFileHandle CreateFileW(string name, uint access, uint share,
            IntPtr security, uint disposition, uint flags, IntPtr template);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool GetFileInformationByHandle(SafeFileHandle handle, out Info info);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool SetFileInformationByHandle(SafeFileHandle handle, int kind,
            ref byte disposition, uint size);
        static long Time(System.Runtime.InteropServices.ComTypes.FILETIME t) {
            return ((long)t.dwHighDateTime << 32) | (uint)t.dwLowDateTime;
        }
        // Returns eligible/deleted length; -1 means unsafe, locked, recent or inaccessible.
        public static long Visit(string path, long cutoff, bool apply) {
            var parents = new List<SafeFileHandle>();
            try {
                path = Path.GetFullPath(path);
                if (path.Length > 245 || path.StartsWith(@"\\") || path.Substring(2).Contains(":")) return -1;
                string volume = Path.GetPathRoot(path);
                if (new DriveInfo(volume).DriveType != DriveType.Fixed) return -1;
                string parent = volume;
                string relative = Path.GetDirectoryName(path).Substring(volume.Length);
                var parts = new List<string>(); parts.Add("");
                if (relative.Length > 0) parts.AddRange(relative.Split(Path.DirectorySeparatorChar));
                foreach (string part in parts) {
                    if (part.Length > 0) parent = Path.Combine(parent, part);
                    // Deny parent writes/deletion while checking the child. Never follow reparse points.
                    var h = CreateFileW(parent, 0x80, 1, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero);
                    parents.Add(h); Info pi;
                    if (h.IsInvalid || !GetFileInformationByHandle(h, out pi) ||
                        (pi.Attributes & 0x400) != 0 || (pi.Attributes & 0x10) == 0) return -1;
                }
                using (var h = CreateFileW(path, 0x80000080u | (apply ? 0x10000u : 0u), 0,
                    IntPtr.Zero, 3, 0x00200000, IntPtr.Zero)) {
                    Info i;
                    if (h.IsInvalid || !GetFileInformationByHandle(h, out i) || i.Links != 1 ||
                        (i.Attributes & (0x400u | 0x10u | 0x1u | 0x1000u)) != 0 ||
                        Time(i.Write) >= cutoff || Time(i.Access) >= cutoff) return -1;
                    long length = ((long)i.SizeHigh << 32) | i.SizeLow;
                    if (apply) {
                        byte delete = 1;
                        if (!SetFileInformationByHandle(h, 4, ref delete, 1)) return -1;
                    }
                    return length;
                }
            } catch (IOException) { return -1; }
              catch (UnauthorizedAccessException) { return -1; }
              finally { for (int j = parents.Count - 1; j >= 0; --j) parents[j].Dispose(); }
        }
    }
}
