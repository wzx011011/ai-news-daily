# 字体（自备，离线渲染用）

`ai-daily-studio.html` 通过 `local-fonts.css` 引用本目录的 `*.woff2` 子集字体
（由 Google Fonts 子集化生成，字体本身为 OFL 开源字体）。

本包只随附 `local-fonts.css`，不含字体二进制：

- 需要离线、确定性渲染时，请把你有权使用的字体子集 `*.woff2` 放到本目录；
- 若不放，渲染会回退系统字体——版式可看、质感打折；
- 也可以删除/替换 `local-fonts.css` 为自备字体方案。
