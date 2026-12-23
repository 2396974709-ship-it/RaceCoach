/** 把一次构建的脚本和样式放到同一版本目录，首页切换到该目录。 */

import { createHash } from "node:crypto";
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const frontend = fileURLToPath(new URL("./", import.meta.url));
const output = join(frontend, "dist");
const homepage = join(frontend, "index.html");

// 浏览器与后端使用同一份动作和选项目录，避免一端新增后另一端无法保存。
const catalog = readFileSync(join(frontend, "..", "racecoach", "domain", "intake_catalog.json"), "utf8");
writeFileSync(join(output, "intake_catalog.js"), `/** 构建时从共用训练选项目录生成。 */\nexport default ${JSON.stringify(JSON.parse(catalog))};\n`);
const scripts = readdirSync(output).filter(name => name.endsWith(".js")).sort();
const files = scripts.map(name => [name, readFileSync(join(output, name))]);
files.push(["styles.css", readFileSync(join(frontend, "styles.css"))]);

// 任一模块或样式改变都会更新目录名，浏览器里的相对导入也会随目录切换。
const hash = createHash("sha256");
for (const [name, content] of files) hash.update(`${name}:${content.length}:`).update(content);
const version = `ui-${hash.digest("hex").slice(0, 12)}`;
const destination = join(output, version);

const page = readFileSync(homepage, "utf8");
const assetPath = /\/assets\/ui-[a-f0-9]{12}(?=\/(?:main\.js|styles\.css)")/g;
if (Array.from(page.matchAll(assetPath)).length !== 2) {
  throw new Error("首页缺少脚本或样式的版本路径。");
}

// 资源全部就绪后再切换首页，运行中的服务在下次打开首页时即可读到新地址。
mkdirSync(destination, { recursive: true });
for (const [name, content] of files) writeFileSync(join(destination, name), content);
const nextPage = page.replace(assetPath, `/assets/${version}`);
if (nextPage !== page) writeFileSync(homepage, nextPage, "utf8");
