using System;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using UnityEditor;
using UnityEditor.Build;
using UnityEditor.Build.Reporting;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace GeoX.ProjQualification
{
    public static class ProbeBuild
    {
        private const string ApkPath = "build/GeoX-ProjQualification.apk";
        private const string ResultPath = "build/build-result.txt";
        private const string IdentityPath = "build/build-identity.json";
        private const string ScenePath = "Assets/Qualification.unity";

        public static void BuildAndroid()
        {
            if (!File.Exists("qualification-project.marker"))
                throw new InvalidOperationException("This is not a qualification project.");

            Directory.CreateDirectory("build");
            if (File.Exists(ApkPath) || File.Exists(ResultPath) || File.Exists(IdentityPath))
                throw new IOException("Existing build evidence requires a fresh qualification project.");

            // Claim the trial before changing settings or writing outputs.
            using (File.Open("build/qualification-build-started", FileMode.CreateNew)) { }
            try
            {
                BuildPlayer();
            }
            catch (Exception exception)
            {
                File.AppendAllText(ResultPath, exception + Environment.NewLine);
                throw;
            }
        }

        private static void BuildPlayer()
        {
            PlayerSettings.SetScriptingBackend(NamedBuildTarget.Android, ScriptingImplementation.IL2CPP);
            PlayerSettings.Android.targetArchitectures = AndroidArchitecture.ARM64;
            PlayerSettings.Android.minSdkVersion = AndroidSdkVersions.AndroidApiLevel29;
            PlayerSettings.Android.targetSdkVersion = AndroidSdkVersions.AndroidApiLevel34;
            PlayerSettings.SetApplicationIdentifier(NamedBuildTarget.Android,
                "edu.wustl.fossett.geoxprojqualification");
            PlayerSettings.productName = "GeoX PROJ Qualification";
            PlayerSettings.Android.forceInternetPermission = false;
            PlayerSettings.Android.useCustomKeystore = false;
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            new GameObject("Qualification").AddComponent<ProbePlayer>();
            new GameObject("Camera").AddComponent<Camera>();
            if (!EditorSceneManager.SaveScene(scene, ScenePath))
                throw new IOException("Could not save the qualification scene.");
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
            AssetDatabase.SaveAssets();

            var before = SnapshotInputs();
            BuildReport report = BuildPipeline.BuildPlayer(new BuildPlayerOptions
            {
                scenes = new[] { ScenePath },
                target = BuildTarget.Android,
                locationPathName = ApkPath,
                options = BuildOptions.Development
            });
            string[] messages = report.steps.SelectMany(step => step.messages)
                .Where(message => message.type != LogType.Log)
                .Select(message => message.type + ": " + message.content).ToArray();
            File.WriteAllText(ResultPath, report.summary.result + "\nErrors: " +
                report.summary.totalErrors + "\nWarnings: " + report.summary.totalWarnings + "\n" +
                string.Join("\n", messages));
            bool succeeded = report.summary.result == BuildResult.Succeeded &&
                report.summary.totalErrors == 0;
            if (succeeded)
            {
                AssetDatabase.SaveAssets();
                var identity = new BuildIdentity
                {
                    before = before,
                    after = SnapshotInputs(),
                    apkSha256 = Sha256(ApkPath),
                    buildResultSha256 = Sha256(ResultPath)
                };
                using (var stream = File.Open(IdentityPath, FileMode.CreateNew))
                using (var writer = new StreamWriter(stream))
                    writer.Write(JsonUtility.ToJson(identity, true));
            }

            EditorApplication.Exit(succeeded ? 0 : 1);
        }

        private static FileHash[] SnapshotInputs()
        {
            return new[] { "Assets", "Packages", "ProjectSettings" }
                .SelectMany(area => Directory.GetFiles(area, "*", SearchOption.AllDirectories))
                .OrderBy(path => path, StringComparer.Ordinal)
                .Select(path => new FileHash { path = path.Replace('\\', '/'), sha256 = Sha256(path) })
                .ToArray();
        }

        private static string Sha256(string path)
        {
            using (var stream = File.OpenRead(path))
            using (var hash = SHA256.Create())
                return BitConverter.ToString(hash.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
        }

        [Serializable]
        private sealed class BuildIdentity
        {
            public FileHash[] before;
            public FileHash[] after;
            public string apkSha256;
            public string buildResultSha256;
        }

        [Serializable]
        private sealed class FileHash
        {
            public string path;
            public string sha256;
        }
    }
}
