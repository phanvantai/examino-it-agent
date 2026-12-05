/** Liệt kê các group tài khoản bot đang tham gia: ID | tên | số thành viên. */
import { Zalo } from "zca-js";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const credentials = JSON.parse(
  fs.readFileSync(path.join(ROOT, "credentials.json"), "utf-8")
);
const zalo = new Zalo({ selfListen: false, logging: false });
const api = await zalo.login(credentials);
const { gridVerMap } = await api.getAllGroups();
const ids = Object.keys(gridVerMap ?? {});
console.log(`Tổng số group: ${ids.length}`);
if (ids.length) {
  const info = await api.getGroupInfo(ids);
  for (const id of ids) {
    const g = info.gridInfoMap?.[id];
    console.log(`${id} | ${g?.name ?? "(không tên)"} | ${g?.totalMember ?? "?"} thành viên`);
  }
}
process.exit(0);
