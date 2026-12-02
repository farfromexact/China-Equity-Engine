import fs from 'node:fs/promises';
import path from 'node:path';
import {createRequire} from 'node:module';
import {fileURLToPath, pathToFileURL} from 'node:url';

const base = path.dirname(fileURLToPath(import.meta.url));
const appModules = createRequire(path.join(path.dirname(path.dirname(process.execPath)), 'package.json'));
const {Workbook, SpreadsheetFile} = await import(pathToFileURL(appModules.resolve('@oai/artifact-tool')).href);
const layout = JSON.parse(await fs.readFile(path.join(base, 'workbook_layout.json'), 'utf8'));
const wb = Workbook.create();
const cover = wb.worksheets.add('覆盖总览');
const navy = '#173449', teal = '#00786F', grey = '#576B77', pale = '#E8F3F1';
cover.showGridLines = false;
cover.tabColor = teal;
const cell = (sheet, row, col, height, width) => sheet.getRangeByIndexes(row, col, height, width);
function band(range, fill, color, size = 11) {
  range.format.fill = fill;
  range.format.font = {name:'Microsoft YaHei', bold:true, size, color};
  range.format.verticalAlignment = 'center';
}
function banner(sheet, n, message, fill, color, size, height) {
  const range = cell(sheet, n, 0, 1, 6);
  range.merge();
  sheet.getCell(n, 0).values = [[message]];
  band(range, fill, color, size);
  range.format.rowHeightPx = height;
}
const widths = [142, 106, 91, 114, 114, 424];
widths.forEach((w, i) => {cell(cover, 0, i, 1, 1).format.columnWidthPx = w;});
banner(cover, 0, 'A股市场研究数据包', navy, '#FFFFFF', 20, 46);
banner(cover, 1, '数据截至 2026-12-01   ·   官方 WindPy   ·   北京时间', navy, '#D7ECE9', 11, 31);
banner(cover, 3, '数据覆盖与披露时点', pale, navy, 12, 29);
const header = cell(cover, 4, 0, 1, 6);
header.values = [['数据表', '明细行', '日期数', '最早日期', '最晚日期', '范围与限制']];
band(header, teal, '#FFFFFF'); header.format.rowHeightPx = 26;
function excelDate(s) {return s ? (Date.parse(s + 'T00:00:00Z') / 86400000 + 25569) : null;}
for (const [i, m] of layout.cover.entries()) {
  const row = cell(cover, i+5, 0, 1, 6);
  row.values = [[m.title, m.rows, m.days, excelDate(m.start), excelDate(m.end), m.note]];
  row.format.font = {name:'Microsoft YaHei', size:10, color:navy};
  row.format.verticalAlignment = 'center';
  if (i % 2 === 0) row.format.fill = '#F0F5F6';
  row.format.rowHeightPx = 28;
}
cell(cover,5,1,13,1).setNumberFormat('#,##0');
cell(cover,5,3,13,2).setNumberFormat('yyyy-mm-dd');
banner(cover, 19, '使用说明', pale, navy, 12, 29);
for (const [i, s] of [
  '各数据页保留全部 CSV 记录。空白代表缺报、不适用或输入不足，细分原因见字段字典和质量报告。',
  '日期按对应市场交易日标示。提取时刻和逐笔观测时刻保留 UTC+08:00；海外收盘对齐见跨资产表。',
  '期指使用挂牌合约；ETF 净申赎为估算；期权有符号 Gamma 为情景。政策传闻尚未获得 Wind 原文证实。'
].entries()) banner(cover, 20+i, s, '#FFFFFF', grey, 10, 24);
cover.freezePanes.freezeRows(5);
const renderDir = path.join(base, 'previews');
await fs.mkdir(renderDir, {recursive:true});
async function render(name, range, filename) {
  const img = await wb.render({sheetName:name, range, scale:1, format:'png'});
  await fs.writeFile(path.join(renderDir, filename), new Uint8Array(await img.arrayBuffer()));
}
for (const [i, data] of layout.sheets.entries()) {
  const sh = wb.worksheets.add(data.name);
  sh.tabColor = i < 13 ? (i < 10 ? teal : '#41658B') : '#7A8790';
  sh.showGridLines = true;
  const n = data.columns.length;
  const h = cell(sh,0,0,1,n);
  h.values = [data.columns];
  band(h, i < 10 ? navy : '#294D6B', '#FFFFFF', 10);
  h.format.rowHeightPx = 30;
  if (data.sample.length) cell(sh,1,0,data.sample.length,n).values = data.sample;
  for (let j = 0; j < n; j++) {
    const title = data.columns[j], type = data.types[j];
    const w = Math.min(395, Math.max(93, title.length * 7.4 + 22,
      type === 'time' ? 200 : type === 'date' ? 113 :
      (title.includes('request_id') ? 198 : data.widths[j])));
    cell(sh,0,j,1,1).format.columnWidthPx = w;
    if (type === 'date') cell(sh,1,j,Math.max(1,data.sample.length),1).setNumberFormat('yyyy-mm-dd');
  }
  sh.freezePanes.freezeRows(1);
  await render(data.name, 'A1:D4', 'tab_' + String(i+1).padStart(2, '0') + '.png');
}
wb.recalculate();
const check = await wb.inspect({kind:'region',sheetId:'覆盖总览',range:'A5:F7',maxChars:1800});
await fs.writeFile(path.join(base,'workbook_cover_inspection.txt'), check.ndjson ?? String(check));
await render('覆盖总览','A1:F23','cover.png');
const book = await SpreadsheetFile.exportXlsx(wb);
await book.save(path.join(base,'workbook_template.xlsx'));
