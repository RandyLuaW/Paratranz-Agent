## 改动说明 / Summary

<!-- 说明本次改动解决了什么问题或新增了什么能力 -->

## 设计与红线核对 / Checklist

- [ ] **唯一实现**：同类能力没有引入重复实现或冗余兜底分支
- [ ] **无假降级 / 无假成功**：失败、截断或权限不足均明确报错，不伪造空结果或成功态
- [ ] **凭据安全**：不写入/不泄露 Token 与 API Key，新增错误/日志出口均经过脱敏
- [ ] **危险闸门**：涉及本机代码执行或覆盖用户文件的动作，闸门位于工具层而非仅路由层
- [ ] **回归测试**：针对新功能或修复已补充断言测试（若是修 Bug，修复前断言必失败）

## 本地验证结果 / Verification

请贴出与 CI 同源的四件套执行结果：

```bash
python -m ruff check --select F,E9,B,S102,S301,S307,S506,S608,ASYNC src tests smoke.py web_smoke.py tools
python -m pytest tests -o addopts="" -q
python smoke.py
python web_smoke.py
```

- [ ] ruff 全绿
- [ ] pytest 全绿
- [ ] smoke.py 全绿
- [ ] web_smoke.py 全绿
