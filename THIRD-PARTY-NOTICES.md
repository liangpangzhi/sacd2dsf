# 第三方组件与版权声明 / Third-Party Notices

本项目（sacd2dsf）为个人开发的非官方第三方 fnOS 应用，与飞牛官方无关联。
自有代码以 MIT 许可发布（见 `LICENSE`）。以下组件版权归其各自作者所有。

---

## sacd_extract

- **用途**：实际执行 SACD ISO → DSF/DSDIFF 的解码与分轨
- **版本**：`0.3.9.3-107-g01c90dd`（构建时可通过程序内「工具版本」查看）
- **来源**：SACD Ripper 项目及其 EuFlo 增强分支的社区构建产物
- **许可**：GNU General Public License v2.0（GPL-2.0）
- **版权**：归 SACD Ripper / sacd_extract 原作者及贡献者所有

### 分发说明

- 本仓库**源码中不包含** `sacd_extract` 二进制（`app/bin/sacd_extract` 已在 `.gitignore` 中排除）。
- 本项目的 Release 附件 `sacd2dsf-*.fpk` 中**内嵌**了该二进制，以便用户在 NAS 上免安装依赖直接运行。
- 依据 GPL-2.0：
  - 该二进制的源码可从上游 SACD Ripper / sacd_extract 项目获取；
  - 若你基于本项目再次分发包（fpk），须同样遵守 GPL-2.0 的条款与源码提供义务；
  - 本项目作者不对该二进制的正确性、合法性作任何担保。

---

## 其他

- 应用图标、前端页面、后端服务代码：由本项目作者原创（MIT）。
- 本项目不包含任何音乐内容、SACD 镜像或受版权保护的媒体素材。
- 「飞牛」「fnOS」等名称、标识归其权利人所有，本项目仅为描述兼容平台而提及，不构成任何官方关联。
