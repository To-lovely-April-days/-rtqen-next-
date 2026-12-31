// 走查：把每一页都真的打开、点一遍，记下控制台报错和没成功的请求，并截图。
//
//   cd web && node tests/smoke/stack.mjs node tests/smoke/walk.mjs            全部（几分钟）
//   cd web && node tests/smoke/stack.mjs node tests/smoke/walk.mjs admin      只跑一部分：chat / local / front / biz / files / admin / safe
//   STACK_DIST=true node tests/smoke/stack.mjs node tests/smoke/walk.mjs      用打包好的界面和 nginx 模板里的响应头跑（先 pnpm build）
//   STACK_MODE=approve node tests/smoke/stack.mjs node tests/smoke/walk.mjs approve   工具先问用户的那种（单独一套环境）
//   STACK_HQ=true node tests/smoke/stack.mjs node tests/smoke/walk.mjs hq             全集团共用一套（自己就是总部）
//
// 截图和 <部分>-result.json 放在 SMOKE_SHOTS（默认 tests/smoke/out）。步骤都过、控制台没有报错才算过；
// 没成功的请求只列出来不算没过（有的是故意试的）。
const ALL = ['chat', 'local', 'front', 'biz', 'files', 'admin', 'safe'];
const pick = process.argv.slice(2);
let ok = true;
for (const name of pick.length ? pick : ALL) {
  console.log(`\n── ${name} ──`);
  const t = Date.now();
  const { default: run } = await import(`./walk-${name}.mjs`);
  ok = (await run()) && ok;
  console.log(`用时 ${Math.round((Date.now() - t) / 1000)} 秒`);
}
process.exit(ok ? 0 : 1);
