using System.Reflection.PortableExecutable;
using System.Text;
using ICSharpCode.Decompiler;
using ICSharpCode.Decompiler.CSharp;
using ICSharpCode.Decompiler.Metadata;

Console.OutputEncoding = Encoding.UTF8;

if (args.Length < 1 || !File.Exists(args[0]))
{
    Console.Error.WriteLine("Usage: torii-otd-decompile <path-to-dll>");
    return 2;
}

string dllPath = args[0];

try
{
    using var stream = new FileStream(dllPath, FileMode.Open, FileAccess.Read, FileShare.Read);
    using var peFile = new PEFile(
        Path.GetFileName(dllPath),
        stream,
        PEStreamOptions.PrefetchEntireImage
    );

    if (!peFile.Reader.HasMetadata)
    {
        Console.Error.WriteLine("NOT_MANAGED_DOTNET");
        return 3;
    }

    // Isolated resolver: resolve BCL assemblies only, never probe untrusted directories.
    var resolver = new UniversalAssemblyResolver(
        mainAssemblyFileName: null,
        throwOnError: false,
        targetFramework: peFile.DetectTargetFrameworkId()
    );

    var settings = new DecompilerSettings(LanguageVersion.Latest)
    {
        ThrowOnAssemblyResolveErrors = false,
        ShowXmlDocumentation = true,
        UsingDeclarations = true,
        AlwaysShowEnumMemberValues = true,
    };

    var decompiler = new CSharpDecompiler(peFile, resolver, settings);
    string code = decompiler.DecompileWholeModuleAsString();

    const int maxChars = 512 * 1024;
    if (code.Length > maxChars)
        code = code[..maxChars] + "\n// ... [truncated at 512 KB] ...\n";

    Console.Write(code);
    return 0;
}
catch (Exception ex)
{
    Console.Error.WriteLine($"DECOMPILE_ERROR: {ex.GetType().Name}: {ex.Message}");
    return 1;
}
