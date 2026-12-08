/* ============================================================
 * 多人搜索（`luwen + steven`）的输入识别 —— 两个 store 共用
 * ============================================================
 * 只做「这串输入算不算人名表达式」与「归一后的原文」，**不解析人**：
 * 姓名 / 拼音 -> personCode 在后端 `processor/contact/personQuery.py` 做。
 * 前端再写一套解析规则，就会出现「同一个词在两个页面搜出不同结果」。
 *
 * 这里的唯一职责是**路由**：
 *   · 含 + 的多 token 输入 -> 传 `personQuery`（照片流 AND 合影 / 人物库 OR 列出）
 *   · 其余 -> 按原 `keyword` 语义走（照片：路径 / 地点 / 机型；人物：姓名等）
 */

/** 全角 `＋` 归一成半角 `+`，并去掉首尾空白（中文输入法下两者码位不同） */
export function normalizePersonQuery(text) {
  return String(text ?? '').replace(/＋/g, '+').trim()
}

/** 拆出非空 token（保序；`a + + b` 等价于 `a + b`） */
export function personQueryTokens(text) {
  return normalizePersonQuery(text)
    .split('+')
    .map((one) => one.trim())
    .filter(Boolean)
}

/**
 * 这串输入是否按「多个人名」处理。
 *
 * 两个刻意的判据：
 *   ① **至少两个非空 token** —— 单个 token（含以 `+` 开头、`+` 后跟数字的
 *      电话号码 `+8613800138000`）不算多人表达式，仍走原 keyword。
 *   ② **含 `@` 的一律不算** —— 邮箱别名常带 `+`（`name+tag@example.com`），
 *      把它拆成人名会破坏人物库原有的邮箱搜索。
 */
export function hasPersonQuery(text) {
  const normalized = normalizePersonQuery(text)
  if (!normalized || normalized.includes('@')) return false
  return personQueryTokens(normalized).length > 1
}
