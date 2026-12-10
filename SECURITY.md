# 安全策略（Security Policy）

## 报告安全问题

如果你发现本项目存在安全漏洞、凭据泄露或敏感数据暴露，请不要公开提交 Issue。
请通过以下方式私下联系维护者：

- 在仓库的 **Security → Report a vulnerability** 中提交私密报告（GitHub Private Vulnerability Reporting）；或
- 通过仓库维护者公开资料中的联系方式私下联系。

我们会在收到报告后尽快确认并处理，修复前请勿公开细节。

## 凭据与密钥

- 本仓库 **不提交任何真实 API Key、密码、Cookie、账户凭据或行情数据**；
- 本地配置请放在 `backend/configs/settings.json`（已被 `.gitignore` 忽略），
  模板见 [`backend/configs/settings.example.json`](backend/configs/settings.example.json)；
- 行情/财务/公告等数据库位于 `data/`（已被忽略），需自行准备数据源；
- 如果怀疑某凭据曾被提交，请立即在对应平台轮换该凭据，并私下报告。

## 支持范围

本仓库为研究/学习用途的本地工具，不提供任何投资建议；安全问题仅针对代码与仓库本身。
