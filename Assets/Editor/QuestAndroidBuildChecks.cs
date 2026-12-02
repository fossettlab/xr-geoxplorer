using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Xml.Linq;

namespace GeoXEditor
{
    internal enum ProjectSettingsChange
    {
        ByteIdentical,
        WindowsStoreCapabilityOrder,
        PendingXrPreloadFlush,
        OtherChanges
    }

    internal static class QuestAndroidBuildChecks
    {
        private static readonly XNamespace Android = "http://schemas.android.com/apk/res/android";
        private const string Activity = "com.unity3d.player.UnityPlayerActivity";
        private const string GameActivity = "com.unity3d.player.UnityPlayerGameActivity";
        private const string GameTheme = "@style/BaseUnityGameActivityTheme";
        private const string NativeLibrary = "android.app.lib_name";
        private const string VrCategory = "com.oculus.intent.category.VR";

        internal static string CaptureFailures(Action build, Action inspect)
        {
            string errorMessage = null;
            try
            {
                build();
            }
            catch (Exception error)
            {
                errorMessage = error.ToString();
            }
            finally
            {
                try
                {
                    inspect();
                }
                catch (Exception error)
                {
                    errorMessage = errorMessage == null ? error.ToString()
                        : errorMessage + Environment.NewLine + error;
                }
            }
            return errorMessage;
        }

        internal static void RequireCleanXrPreloadBaseline(string[] before, string[] targets)
        {
            if (before.Intersect(targets, StringComparer.Ordinal).Any())
                throw new InvalidOperationException(
                    "Remove the existing Android XR settings from Player Settings Preloaded Assets before building a Quest candidate.");
        }

        internal static bool CanRestorePreloads(string[] before, string[] after, string[] transient)
        {
            return !before.SequenceEqual(after) &&
                before.Where(id => !transient.Contains(id)).SequenceEqual(after.Where(id => !transient.Contains(id)));
        }

        internal static ProjectSettingsChange CompareProjectSettings(byte[] before, byte[] after)
        {
            if (before.SequenceEqual(after))
                return ProjectSettingsChange.ByteIdentical;

            // Unity serializes this flat Windows capability map in varying order during Android builds.
            // Compare every other byte in place and leave serialization to the Editor.
            try
            {
                string first = SortWindowsStoreCapabilities(before);
                string second = SortWindowsStoreCapabilities(after);
                if (first != null && string.Equals(first, second, StringComparison.Ordinal))
                    return ProjectSettingsChange.WindowsStoreCapabilityOrder;
            }
            catch (DecoderFallbackException)
            {
                // Differing non-UTF-8 input cannot match Unity's text serialization.
            }

            return ProjectSettingsChange.OtherChanges;
        }

        internal static bool HasPendingXrPreloadFlush(
            byte[] before, byte[] after, string[] liveBefore, string[] liveAfter, string[] during, string[] owned)
        {
            if (!liveBefore.SequenceEqual(liveAfter) || owned.Length != 2 ||
                owned.Any(id => id == null || id == "0") || owned[0] == owned[1])
                return false;

            var original = ReadPreloadBlock(before);
            var pending = ReadPreloadBlock(after);
            if (original.Block == null || pending.Block == null ||
                !original.Rows.Select(PreloadIdentity).SequenceEqual(liveBefore) ||
                !pending.Rows.Select(PreloadIdentity).SequenceEqual(during))
                return false;

            foreach (string id in owned)
            {
                Match[] rows = pending.Rows.Where(row => PreloadIdentity(row) == id).ToArray();
                if (rows.Length != 1 || rows[0].Groups["type"].Value != "2")
                    return false;
            }

            // The processors own only their two asset references. Every other row must retain its bytes and order.
            if (!original.Rows.Where(row => !owned.Contains(PreloadIdentity(row))).Select(row => row.Value)
                .SequenceEqual(pending.Rows.Where(row => !owned.Contains(PreloadIdentity(row))).Select(row => row.Value)))
                return false;

            string normalized = pending.Document.Remove(pending.Block.Index, pending.Block.Length)
                .Insert(pending.Block.Index, original.Block.Value);
            return CompareProjectSettings(before, Encoding.UTF8.GetBytes(normalized)) != ProjectSettingsChange.OtherChanges;
        }

        internal static string[] ReadProjectSettingsPreloadIds(byte[] settings)
        {
            return ReadPreloadBlock(settings).Rows?.Select(PreloadIdentity).ToArray();
        }

        private static (string Document, Match Block, Match[] Rows) ReadPreloadBlock(byte[] settings)
        {
            const string header = @"(?m)^  preloadedAssets:";
            const string entry = @"  - \{fileID: (?:(?<id>-?[0-9]+), guid: (?<guid>[0-9a-f]{32}), type: (?<type>[0-9]+)|(?<null>0))\}\r?\n";
            try
            {
                string document = DecodeSettings(settings);
                if (Regex.Matches(document, header).Count != 1)
                    return default;
                Match block = Regex.Match(document, header + @"(?:(?: \[\]\r?\n)|(?:\r?\n(?:" + entry + ")+))");
                if (block.Success)
                {
                    // Do not accept partial lists that stop at an unsupported continuation row.
                    int end = block.Index + block.Length;
                    if (end < document.Length && document.IndexOf("  - ", end, StringComparison.Ordinal) == end)
                        return default;
                    return (document, block, Regex.Matches(block.Value, entry).Cast<Match>().ToArray());
                }
            }
            catch (DecoderFallbackException)
            {
                // Non-UTF-8 data is not a Unity ProjectSettings preload block.
            }
            return default;
        }

        private static string PreloadIdentity(Match row)
        {
            return row.Groups["null"].Success ? "0" : row.Groups["id"].Value + ":" + row.Groups["guid"].Value;
        }

        internal static string[] ChangedProjectSettingsFields(byte[] before, byte[] after)
        {
            try
            {
                var first = PlayerSettingsFields(DecodeSettings(before));
                var second = PlayerSettingsFields(DecodeSettings(after));
                string[] changed = first.Keys.Union(second.Keys, StringComparer.Ordinal).Where(name =>
                    !first.TryGetValue(name, out string original) || !second.TryGetValue(name, out string updated) ||
                    !string.Equals(original, updated, StringComparison.Ordinal)
                ).OrderBy(name => name, StringComparer.Ordinal).ToArray();
                if (changed.Length > 0)
                    return changed;
            }
            catch (DecoderFallbackException)
            {
                // The receipt reports only field names or a structural change.
            }

            return new[] { "<document structure>" };
        }

        private static Dictionary<string, string> PlayerSettingsFields(string contents)
        {
            MatchCollection fields = Regex.Matches(contents, @"(?m)^  ([A-Za-z_][A-Za-z0-9_]*):");
            var result = new Dictionary<string, string>(StringComparer.Ordinal);
            for (int index = 0; index < fields.Count; index++)
            {
                Match field = fields[index];
                string name = field.Groups[1].Value;
                int end = index + 1 < fields.Count ? fields[index + 1].Index : contents.Length;
                string body = contents.Substring(field.Index, end - field.Index);
                result[name] = result.TryGetValue(name, out string existing) ? existing + body : body;
            }
            return result;
        }

        private static string DecodeSettings(byte[] bytes) => new UTF8Encoding(false, true).GetString(bytes);

        private static string SortWindowsStoreCapabilities(byte[] settings)
        {
            string[] lines = DecodeSettings(settings).Split('\n');
            const string parent = "  platformCapabilities:";
            const string windows = "    WindowsStoreApps:";
            int start = Array.FindIndex(lines, line => line.TrimEnd('\r') == parent);
            if (start < 0 || Array.FindLastIndex(lines, line => line.TrimEnd('\r') == parent) != start)
                return null;

            int end = FindSectionEnd(lines, start + 1, "    ");
            int header = Array.FindIndex(lines, start + 1, end - start - 1, line => line.TrimEnd('\r') == windows);
            if (header < 0 || Array.FindLastIndex(lines, end - 1, end - start - 1, line => line.TrimEnd('\r') == windows) != header)
                return null;

            int firstRow = header + 1;
            int rowCount = FindSectionEnd(lines, firstRow, "      ") - firstRow;
            if (rowCount == 0)
                return null;

            var keys = new HashSet<string>(StringComparer.Ordinal);
            for (int index = firstRow; index < firstRow + rowCount; index++)
            {
                Match row = Regex.Match(lines[index], @"\A      ([A-Za-z0-9_]+): (?:True|False)\r?\z");
                if (!row.Success || !keys.Add(row.Groups[1].Value))
                    return null;
            }
            Array.Sort(lines, firstRow, rowCount, StringComparer.Ordinal);
            return string.Join("\n", lines);
        }

        private static int FindSectionEnd(string[] lines, int start, string indent)
        {
            int end = Array.FindIndex(lines, start, line => !line.StartsWith(indent, StringComparison.Ordinal));
            return end < 0 ? lines.Length : end;
        }

        internal static void ValidateApk(Stream apk)
        {
            using (var zip = new ZipArchive(apk, ZipArchiveMode.Read, leaveOpen: true))
            {
                foreach (string library in new[] { "libgame.so", "libc++_shared.so" })
                {
                    string path = "lib/arm64-v8a/" + library;
                    var matches = zip.Entries.Where(entry => entry.FullName == path).Take(2).ToArray();
                    if (matches.Length != 1 || matches[0].Length == 0)
                        throw new InvalidDataException("APK must contain one non-empty " + path);
                }
            }
        }

        internal static bool ApplyLauncherSettings(XDocument manifest)
        {
            XElement launcher = FindUnityLauncher(manifest);
            string before = launcher.ToString(SaveOptions.DisableFormatting);
            launcher.SetAttributeValue(Android + "name", GameActivity);
            launcher.SetAttributeValue(Android + "theme", GameTheme);
            launcher.SetAttributeValue(Android + "exported", "true");
            SetMetaData(launcher, "unityplayer.UnityActivity", "true");
            SetMetaData(launcher, NativeLibrary, "game");

            XElement[] filters = LauncherFilters(launcher);
            if (!filters.Any(filter => Named(filter, "category", VrCategory).Any()))
                filters[0].Add(new XElement("category", new XAttribute(Android + "name", VrCategory)));
            return before != launcher.ToString(SaveOptions.DisableFormatting);
        }

        internal static void ValidateLauncher(XDocument manifest)
        {
            XElement launcher = FindUnityLauncher(manifest);
            if ((string)launcher.Attribute(Android + "name") != GameActivity ||
                (string)launcher.Attribute(Android + "theme") != GameTheme ||
                (string)launcher.Attribute(Android + "exported") != "true" ||
                !Named(launcher, "meta-data", NativeLibrary).Any(meta => (string)meta.Attribute(Android + "value") == "game") ||
                !LauncherFilters(launcher).Any(filter => Named(filter, "category", VrCategory).Any()))
            {
                throw new InvalidDataException("The Unity launcher must be an exported GameActivity with the GameActivity theme, the game native library and the Quest VR category.");
            }
        }

        private static XElement FindUnityLauncher(XDocument manifest)
        {
            XElement[] launchers = manifest.Elements("manifest").Elements("application").Elements("activity")
                .Where(activity =>
                {
                    string name = (string)activity.Attribute(Android + "name");
                    return (name == Activity || name == GameActivity) && LauncherFilters(activity).Length > 0;
                }).ToArray();
            if (launchers.Length != 1)
                throw new InvalidDataException("The manifest must contain one Unity MAIN/LAUNCHER activity.");
            return launchers[0];
        }

        private static XElement[] LauncherFilters(XElement activity)
        {
            return activity.Elements("intent-filter")
                .Where(filter => Named(filter, "action", "android.intent.action.MAIN").Any() &&
                    Named(filter, "category", "android.intent.category.LAUNCHER").Any())
                .ToArray();
        }

        private static IEnumerable<XElement> Named(
            XElement parent, string element, string name)
        {
            return parent.Elements(element).Where(child => (string)child.Attribute(Android + "name") == name);
        }

        private static void SetMetaData(XElement activity, string name, string value)
        {
            XElement entry = Named(activity, "meta-data", name).FirstOrDefault();
            if (entry == null)
            {
                entry = new XElement("meta-data", new XAttribute(Android + "name", name));
                activity.Add(entry);
            }
            entry.SetAttributeValue(Android + "value", value);
        }
    }
}
