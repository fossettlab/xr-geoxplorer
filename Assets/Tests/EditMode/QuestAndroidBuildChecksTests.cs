using System;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Text;
using System.Xml.Linq;
using NUnit.Framework;

public sealed class QuestAndroidBuildChecksTests
{
    private static readonly XNamespace Android = "http://schemas.android.com/apk/res/android";

    [Test]
    public void ManifestRepairPreservesUnrelatedEntriesAndIsIdempotent()
    {
        XDocument document = XDocument.Parse(@"<manifest xmlns:android='http://schemas.android.com/apk/res/android'>
    <uses-permission android:name='com.example.PERMISSION' />
    <uses-feature android:name='com.example.FEATURE' />
    <application android:label='App'>
        <activity android:name='com.example.Other' android:exported='false'>
            <intent-filter><action android:name='com.example.ACTION' /></intent-filter>
        </activity>
        <provider android:name='com.example.Provider' android:authorities='com.example.data' />
        <activity android:name='com.unity3d.player.UnityPlayerActivity' android:theme='@style/Old'>
            <intent-filter>
                <action android:name='android.intent.action.MAIN' />
                <category android:name='android.intent.category.LAUNCHER' />
            </intent-filter>
            <intent-filter><action android:name='com.example.DEEP_LINK' /></intent-filter>
            <meta-data android:name='com.example.FeatureSwitch' android:value='on' />
        </activity>
    </application>
</manifest>", LoadOptions.PreserveWhitespace);
        var original = new XDocument(document);
        Assert.That(Invoke("ApplyLauncherSettings", document), Is.True);
        Assert.DoesNotThrow(() => Invoke("ValidateLauncher", document));
        Assert.That(document.Descendants("activity").Last().Attribute(Android + "name").Value,
            Is.EqualTo("com.unity3d.player.UnityPlayerGameActivity"));

        string first = document.ToString(SaveOptions.DisableFormatting);
        Assert.That(Invoke("ApplyLauncherSettings", document), Is.False);
        Assert.That(document.ToString(SaveOptions.DisableFormatting), Is.EqualTo(first));
        foreach (string element in new[] { "uses-permission", "uses-feature", "provider" })
            Assert.That(XNode.DeepEquals(original.Descendants(element).Single(), document.Descendants(element).Single()), Is.True);
        Assert.That(XNode.DeepEquals(original.Descendants("activity").First(), document.Descendants("activity").First()), Is.True);
        XElement launcher = document.Descendants("activity").Last();
        XElement originalLauncher = original.Descendants("activity").Last();
        Assert.That(XNode.DeepEquals(originalLauncher.Elements("intent-filter").Last(), launcher.Elements("intent-filter").Last()), Is.True);
        Assert.That(XNode.DeepEquals(originalLauncher.Element("meta-data"), launcher.Element("meta-data")), Is.True);
    }

    [Test]
    public void ManifestRepairRejectsMissingUnityLauncher()
    {
        var manifest = XDocument.Parse("<manifest><application><activity /></application></manifest>");
        Assert.Throws<InvalidDataException>(() => Invoke("ApplyLauncherSettings", manifest));
    }

    [Test]
    public void ExactArm64LibrariesPass()
    {
        using (var apk = MakeApk("lib/arm64-v8a/libgame.so", "lib/arm64-v8a/libc++_shared.so"))
            Assert.DoesNotThrow(() => Invoke("ValidateApk", apk));
    }

    [TestCase("lib/x86_64/libc++_shared.so")]
    [TestCase("lib/armeabi-v7a/libc++_shared.so")]
    [TestCase("assets/lib/arm64-v8a/libc++_shared.so")]
    public void WrongAbiOrPathDoesNotPass(string library)
    {
        using (var apk = MakeApk("lib/arm64-v8a/libgame.so", library))
            Assert.Throws<InvalidDataException>(() => Invoke("ValidateApk", apk));
    }

    [Test]
    public void MissingGameActivityLibraryDoesNotPass()
    {
        using (var apk = MakeApk("lib/arm64-v8a/libc++_shared.so"))
            Assert.Throws<InvalidDataException>(() => Invoke("ValidateApk", apk));
    }

    [Test]
    public void DuplicateEntryDoesNotPass()
    {
        const string lib = "lib/arm64-v8a/libc++_shared.so";
        using (var apk = MakeApk("lib/arm64-v8a/libgame.so", lib, lib))
            Assert.Throws<InvalidDataException>(() => Invoke("ValidateApk", apk));
    }

    [Test]
    public void ThrownBuildPreservesDiagnosticsAndRestoresOnlyTransientPreloads()
    {
        string[] baseline = { "custom-a", "custom-b" };
        string[] during = { "custom-a", "custom-b", "xr-settings", "openxr-settings" };
        string[] observed = null;
        var transient = new[] { "xr-settings", "openxr-settings" };
        var live = baseline;
        Action build = () =>
        {
            live = during;
            throw new IOException("Gradle aborted after XR preprocess");
        };
        Action inspect = () =>
        {
            observed = live;
            if ((bool)Invoke("CanRestorePreloads", baseline, observed, transient))
                live = baseline;
        };

        string error = (string)Invoke("CaptureFailures", build, inspect);
        Assert.That(error, Does.Contain("Gradle aborted after XR preprocess"));
        Assert.That(observed, Is.EqualTo(during));
        Assert.That(live, Is.EqualTo(baseline));
    }

    [Test]
    public void InspectionErrorDoesNotEraseBuildFailure()
    {
        Action build = () => throw new IOException("Gradle failure");
        Action inspect = () => throw new InvalidDataException("Unrelated configuration changed");
        string error = (string)Invoke("CaptureFailures", build, inspect);
        Assert.That(error, Does.Contain("Gradle failure").And.Contain("Unrelated configuration changed"));
    }

    [Test]
    public void RestorationPreservesPreexistingXrAndRefusesToReorderOtherAssets()
    {
        string[] baseline = { "custom-a", "xr-settings", "custom-b" };
        string[] transient = { "xr-settings", "openxr-settings" };
        Assert.That(Invoke("CanRestorePreloads", baseline, new[] { "custom-a", "custom-b" }, transient), Is.True);
        Assert.That(Invoke("CanRestorePreloads", baseline, new[] { "custom-b", "custom-a" }, transient), Is.False);
        Assert.That(Invoke("CanRestorePreloads", baseline, new[] { "custom-a", "custom-b", "new-custom" }, transient), Is.False);
    }

    private const string Settings = "PlayerSettings:\n" +
        "  preloadedAssets: []\n" +
        "  platformCapabilities:\n" +
        "    WindowsStoreApps:\n" +
        "      EnterpriseAuthentication: False\n" +
        "      InternetClient: True\n" +
        "      Proximity: False\n" +
        "    OtherPlatform:\n" +
        "      Alpha: True\n" +
        "      Beta: False\n" +
        "  nextSetting: 1\n";

    private const string WindowsRows = "      EnterpriseAuthentication: False\n" +
        "      InternetClient: True\n      Proximity: False\n";
    private const string ReorderedWindowsRows = "      InternetClient: True\n      Proximity: False\n" +
        "      EnterpriseAuthentication: False\n";

    [Test]
    public void ReportsByteIdentitySeparatelyFromUnityCapabilityOrder()
    {
        Assert.That(CompareSettings(Settings, Settings), Is.EqualTo("ByteIdentical"));
        string reordered = Settings.Replace(WindowsRows, ReorderedWindowsRows);
        Assert.That(CompareSettings(Settings, reordered), Is.EqualTo("WindowsStoreCapabilityOrder"));
    }

    [TestCase("InternetClient: True", "InternetClient: False")]
    [TestCase("      Proximity: False\n", "")]
    [TestCase("      Proximity: False\n", "      Proximity: False\n      NewCapability: True\n")]
    [TestCase("      Proximity: False", "      InternetClient: False")]
    [TestCase("      Alpha: True\n      Beta: False", "      Beta: False\n      Alpha: True")]
    [TestCase("  nextSetting: 1", "  nextSetting: 2")]
    [TestCase("  preloadedAssets: []", "  preloadedAssets: [{fileID: 1}]")]
    [TestCase("  platformCapabilities:", "  anotherMap:")]
    [TestCase("      Proximity: False", "      Proximity: False # retained comment")]
    public void RejectsChangesBeyondWindowsCapabilityOrder(string find, string replacement)
    {
        string changed = Settings.Replace(WindowsRows, ReorderedWindowsRows).Replace(find, replacement);
        Assert.That(CompareSettings(Settings, changed), Is.EqualTo("OtherChanges"));
    }

    [Test]
    public void RejectsReorderingAnExistingDuplicateCapabilityKey()
    {
        string duplicate = Settings.Replace("Proximity: False", "InternetClient: False");
        string reordered = Settings.Replace(WindowsRows, ReorderedWindowsRows)
            .Replace("Proximity: False", "InternetClient: False");
        Assert.That(CompareSettings(duplicate, reordered), Is.EqualTo("OtherChanges"));
    }

    [Test]
    public void DiagnosesChangedFieldsWithoutExposingTheValues()
    {
        string changed = Settings.Replace("  preloadedAssets: []", "  preloadedAssets: [{fileID: 1}]")
            .Replace("  nextSetting: 1", "  nextSetting: 2");
        Assert.That(Invoke("ChangedProjectSettingsFields", Encoding.UTF8.GetBytes(Settings),
            Encoding.UTF8.GetBytes(changed)), Is.EqualTo(new[] { "nextSetting", "preloadedAssets" }));
    }

    private const string XrGuid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    private const string OpenXrGuid = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
    private const string CustomGuid = "cccccccccccccccccccccccccccccccc";
    private const string XrRow = "  - {fileID: -10, guid: " + XrGuid + ", type: 2}\n";
    private const string OpenXrRow = "  - {fileID: 20, guid: " + OpenXrGuid + ", type: 2}\n";
    private const string CustomRow = "  - {fileID: 30, guid: " + CustomGuid + ", type: 3}\n";
    private static readonly string[] OwnedXr = { "-10:" + XrGuid, "20:" + OpenXrGuid };

    [Test]
    public void PermitsOnlyTheExactObservedXrPreloadsAwaitingDiskFlush()
    {
        string disk = WithPreloads(Settings.Replace(WindowsRows, ReorderedWindowsRows), XrRow + OpenXrRow);
        Assert.That(PendingFlush(Settings, disk), Is.True);
        Assert.That(Invoke("ReadProjectSettingsPreloadIds", Encoding.UTF8.GetBytes(disk)), Is.EqualTo(OwnedXr));
    }

    [TestCase("fileID: -10", "fileID: -11")]
    [TestCase(XrGuid, CustomGuid)]
    [TestCase(", type: 2", ", type: 3")]
    [TestCase(XrRow, XrRow + XrRow)]
    [TestCase(OpenXrRow, "")]
    [TestCase("  nextSetting: 1", "  nextSetting: 2")]
    public void RejectsPendingDiskStateWithIdentityOrSettingsDrift(string find, string replacement)
    {
        string disk = WithPreloads(Settings, XrRow + OpenXrRow).Replace(find, replacement);
        Assert.That(PendingFlush(Settings, disk), Is.False);
    }

    [Test]
    public void RequiresRestoredLivePreloadsAndPreservedOriginalRows()
    {
        string baseline = WithPreloads(Settings, CustomRow);
        string disk = WithPreloads(Settings, CustomRow + XrRow + OpenXrRow);
        string[] original = { "30:" + CustomGuid };
        string[] during = original.Concat(OwnedXr).ToArray();

        Assert.That(PendingFlush(baseline, disk, original, original, during), Is.True);
        Assert.That(PendingFlush(baseline, disk, original, during, during), Is.False);
        Assert.That(PendingFlush(baseline, disk.Replace("type: 3", "type: 2"), original, original, during),
            Is.False);
        Assert.That(PendingFlush(baseline, WithPreloads(Settings, CustomRow + OpenXrRow + XrRow),
            original, original, during), Is.False);
    }

    private static string WithPreloads(string settings, string rows) =>
        settings.Replace("  preloadedAssets: []\n", "  preloadedAssets:\n" + rows);

    private static bool PendingFlush(
        string before, string after, string[] original = null, string[] restored = null, string[] during = null)
    {
        return (bool)Invoke("HasPendingXrPreloadFlush", Encoding.UTF8.GetBytes(before), Encoding.UTF8.GetBytes(after),
            original ?? Array.Empty<string>(), restored ?? Array.Empty<string>(), during ?? OwnedXr, OwnedXr);
    }

    private static string CompareSettings(string before, string after)
    {
        return Invoke("CompareProjectSettings", Encoding.UTF8.GetBytes(before), Encoding.UTF8.GetBytes(after)).ToString();
    }

    [Test]
    public void AllowsEmptyAndUnrelatedXrPreloadBaselines()
    {
        string[] targets = { "android-general", "android-openxr" };
        Assert.DoesNotThrow(() => Invoke("RequireCleanXrPreloadBaseline", Array.Empty<string>(), targets));
        Assert.DoesNotThrow(() => Invoke("RequireCleanXrPreloadBaseline", new[] { "custom", "desktop-xr" }, targets));
    }

    [TestCase("android-general")]
    [TestCase("android-openxr")]
    public void RejectsEitherAndroidXrTargetInBaseline(string target)
    {
        string[] baseline = { "custom", target };
        string[] targets = { "android-general", "android-openxr" };
        var error = Assert.Throws<InvalidOperationException>(() => Invoke("RequireCleanXrPreloadBaseline", baseline, targets));
        Assert.That(error.Message, Does.Contain("Preloaded Assets"));
        Assert.That(baseline, Is.EqualTo(new[] { "custom", target }));
    }

    private static MemoryStream MakeApk(params string[] entries)
    {
        var stream = new MemoryStream();
        using (var zip = new ZipArchive(stream, ZipArchiveMode.Create, leaveOpen: true))
        {
            foreach (string name in entries)
            {
                using (var entry = zip.CreateEntry(name).Open())
                    entry.WriteByte(1);
            }
        }
        stream.Position = 0;
        return stream;
    }

    private static object Invoke(string name, params object[] arguments)
    {
        const string typeName = "GeoXEditor.QuestAndroidBuildChecks";
        // The Editor scripts use Unity's predefined assembly. Standalone tests compile both files together.
        Type checks = Type.GetType(typeName + ", Assembly-CSharp-Editor") ??
                      typeof(QuestAndroidBuildChecksTests).Assembly.GetType(typeName, throwOnError: true);
        MethodInfo method = checks.GetMethod(name, BindingFlags.Static | BindingFlags.NonPublic);
        try
        {
            return method.Invoke(null, arguments);
        }
        catch (TargetInvocationException error)
        {
            ExceptionDispatchInfo.Capture(error.InnerException).Throw();
            throw;
        }
    }
}
