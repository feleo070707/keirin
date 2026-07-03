#!/usr/bin/env node
/**
 * 今日のテーマと切り口を、日付から決定論的に選ぶ。
 * 使い方: node pick_topic.js            -> 今日のテーマをJSONで出力
 *         node pick_topic.js 2026-07-03 -> 指定日のテーマ
 *
 * 同じ日なら常に同じ結果。テーマは日ごとに1つずつ進み、
 * 切り口(angle)も別の周期で回るので、同テーマでも切り口が変わる。
 */
const fs = require("fs");
const path = require("path");

const topics = JSON.parse(
  fs.readFileSync(path.join(__dirname, "topics.json"), "utf8")
);

function dayNumber(dateStr) {
  const d = dateStr ? new Date(dateStr + "T00:00:00Z") : new Date();
  // 1970-01-01 からの通算日数
  return Math.floor(d.getTime() / 86400000);
}

const arg = process.argv[2];
const n = dayNumber(arg);

const topic = topics.topics[n % topics.topics.length];
const angle = topics.angles[n % topics.angles.length];
const persona = topics.personas[n % topics.personas.length];

const out = {
  date: arg || new Date().toISOString().slice(0, 10),
  genre: topics.genre,
  theme: topic.theme,
  keywords: topic.keywords,
  angle,
  persona,
};

console.log(JSON.stringify(out, null, 2));
