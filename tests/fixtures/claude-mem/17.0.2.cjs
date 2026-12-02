// trimmed from claude-mem@17.0.2 plugin/scripts/worker-service.cjs (definitions + buildLauncherPrefix only)
var ZG="chroma-mcp",qlr=2048;var QG="0.2.6",uL=["onnxruntime>=1.20","protobuf<7","chromadb==1.5.9","pydantic<2.14"],Vlr=uL.find(t=>t.startsWith("chromadb=="))?.slice(10)??null;
class Ql{static x(){}static buildLauncherPrefix(e){let r=uL.flatMap(n=>["--with",n]);return["--python",e,...r,"--from",`chroma-mcp==${QG}`,"chroma-mcp"]}static buildPrewarmCommandArgs(e){return e}}
