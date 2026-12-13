"""Extend a validated Windows runtime stage with complete development sources."""
import argparse,json,shutil
from pathlib import Path

def update_developer_docs(out):
 root=Path(__file__).resolve().parents[1]
 for name in ('DEVELOPER-AI-CN.md','build-sub2api-dev.ps1'):
  shutil.copy2(root/'deployment/windows'/name,out/'deployment/windows'/name)
 shutil.copy2(root/'deployment/windows/DEVELOPER-AI-CN.md',out/'DEVELOPER-AI-CN.md')
 for relative in ('PROJECT-AI-CN.md','deployment/windows/PROJECT-AI-CN.md'):
  path=out/relative;text=path.read_text(encoding='utf-8')
  text=text.replace('本包附 Sub2API 可运行定制二进制与现有许可证，并未附其完整 Go 源码；IXBrowser 完全不附带。不要让接手机器上的 AI 假定有这两个项目的源码可直接修改编译。',
   '开发者版同时附 Sub2API 定制二进制与 sources/sub2api 完整前后端源码、锁文件、迁移、测试及现有许可证；构建入口和验证见 DEVELOPER-AI-CN.md。IXBrowser 不附带程序或源码。')
  path.write_text(text,encoding='utf-8')
 for name in ('DEPLOYMENT-AI-CN.md','README-DEPLOY-CN.md'):
  path=out/name;path.write_text(path.read_text(encoding='utf-8')+'\n开发者版另附 sources/sub2api 完整前后端源码；源码构建和优化请读 DEVELOPER-AI-CN.md。\n',encoding='utf-8')
 (out/'START-HERE.md').write_text('# 开发者版入口\n\n不含 IXBrowser。\n\n1. 部署运行：DEPLOYMENT-AI-CN.md\n2. 项目架构：PROJECT-AI-CN.md\n3. Sub2API 前后端源码、构建与优化：DEVELOPER-AI-CN.md\n4. 版本对应关系：SOURCE-PROVENANCE.json\n5. 验证范围：VALIDATION-DEVELOPER.txt\n\n完整源码位于 sources/sub2api；运行程序仍在 services/sub2api，构建不会自动覆盖运行文件。\n',encoding='utf-8')
 shutil.copy2(root/'scripts/build_developer_bundle.py',out/'scripts/build_developer_bundle.py')

def main():
 p=argparse.ArgumentParser();p.add_argument('--base-stage',type=Path,required=True);p.add_argument('--sub2api-source',type=Path,required=True);p.add_argument('--output',type=Path,required=True);a=p.parse_args()
 base=a.base_stage.resolve();src=a.sub2api_source.resolve();out=a.output.resolve()
 assert (src/'backend/go.mod').is_file() and (src/'frontend/pnpm-lock.yaml').is_file()
 assert not out.exists()
 def ignore_base(directory,names):
  return [n for n in names if n in ('__pycache__','.pytest_cache') or n.endswith(('.pyc','.pyo','.log')) or (Path(directory)==base and n in ('data','logs'))]
 shutil.copytree(base,out,ignore=ignore_base)
 def ignore_source(directory,names):
  ignored=[]
  for n in names:
   if n in ('.git','node_modules','coverage','audit.json','__pycache__') or n.startswith('.tmp') or n.endswith(('.exe','.log','.bak','.tsbuildinfo','.pyc')):
    ignored.append(n)
   elif n.startswith('.env') and not n.endswith(('.example','.sample')):ignored.append(n)
  return ignored
 shutil.copytree(src,out/'sources/sub2api',ignore=ignore_source)
 workspace=out/'sources/sub2api/frontend/pnpm-workspace.yaml'
 if workspace.exists():
  workspace.write_text(workspace.read_text(encoding='utf-8').replace('esbuild: set this to true or false','esbuild: true').replace('vue-demi: set this to true or false','vue-demi: true'),encoding='utf-8')
 (out/'data').mkdir();(out/'logs').mkdir()
 config={'host':'127.0.0.1','port':18110,'ixbrowser_api':'http://127.0.0.1:53200','accounts':[], 'backend':'gflow-cli','poll_timeout_seconds':1800,'submission_timeout_seconds':180,'quota_refresh_interval_seconds':3600,'profile_cooldown_seconds':180,'profile_cooldown_max_seconds':300,'round_robin_bound_accounts':False}
 (out/'data/adapter.json').write_text(json.dumps(config,indent=2),encoding='utf-8')
 metadata=json.loads((out/'BUILD.json').read_text());metadata.update(edition='developer',sub2api_source_included=True)
 (out/'BUILD.json').write_text(json.dumps(metadata,indent=2),encoding='utf-8')
 update_developer_docs(out)
 print('DEVELOPER_STAGE',out,flush=True)

if __name__=='__main__':main()
