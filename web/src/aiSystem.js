// 仅匹配 ai/package.py 的固定句式。动态部分限数字、日期和已知代号。
const rules = [
  [/^行业数据为收盘后快版，温度当晚更新。$/, 'Sector data is a preliminary post-close snapshot. Temperature updates later tonight.', 'Les données sectorielles sont provisoires après la clôture. La température sera mise à jour ce soir.', '業種データは引け後の速報値です。温度は当日夜に更新されます。'],
  [/^W′ 今天亮 (\d+) 盏，至少 2 盏才触发。$/, 'W′: $1 lights on. At least 2 trigger a warning.', 'W′ : voyants allumés : $1. Il en faut au moins 2 pour déclencher une alerte.', 'W′：本日$1灯が点灯。2灯以上で警告が出ます。'],
  [/^W′：(缺失|[01])。$/, 'W′: $1.', 'W′ : $1.', 'W′：$1。'],
  [/^红灯在等待熄灭：已连续 (\d+) 天未触发，再有 (\d+) 个交易日未触发即熄灭。$/, 'Red remains on. Consecutive clear sessions: $1. Further clear sessions needed: $2.', 'Le voyant rouge reste allumé. Séances consécutives sans alerte : $1. Séances supplémentaires requises : $2.', '赤信号が継続中です。$1日連続で発動せず、あと$2取引日連続で発動しなければ消灯します。'],
  [/^SPX 1 日 (.+?)，5 日 (.+?)，20 日 (.+?)；相对 50 日均线 (.+?)；距 252 日高点 (.+?)；VIX (.+?)。$/,
    'SPX 1 day: $1, 5 days: $2, 20 days: $3. Relative to the 50-day average: $4. Distance from the 252-day high: $5. VIX: $6.',
    'SPX sur 1 jour : $1, 5 jours : $2, 20 jours : $3. Écart à la moyenne sur 50 jours : $4. Écart au sommet sur 252 jours : $5. VIX : $6.',
    'SPX 1日 $1、5日 $2、20日 $3。50日移動平均比 $4。252日高値からの乖離 $5。VIX $6。'],
  [/^(VIX) ([\d-]+) 早期历史与公开记录相差超过 0.02，采用公开记录值 ([\d.]+)。$/, '$1 on $2 differed from the public record by more than 0.02. Public value used: $3.', '$1 le $2 : écart supérieur à 0,02 avec le relevé public. Valeur publique retenue : $3.', '$2の$1は公開記録との差が0.02を超えたため、公開値$3を使用しました。'],
  [/^程序算出的 ((?:L[123]|G2)(?:、(?:L[123]|G2))*) 状态与正式灯不一致，以正式灯为准，该灯的离触发线写缺失。$/, '$1: calculated and official readings differ. Official readings used. Distance to threshold unavailable.', '$1 : écart entre calcul et relevé officiel. Le relevé officiel prévaut. Distance au seuil indisponible.', '$1の計算結果と公式値が異なるため公式値を採用し、しきい値までの距離は欠損としました。'],
  [/^高收益利差观测日 ([\d-]+)，落后超过 1 个交易日，未采用过期报价。$/, 'High-yield spread dated $1 excluded: more than one session old.', 'Écart de crédit à haut rendement du $1 exclu : retard supérieur à une séance.', '$1のハイイールド債スプレッドは1取引日を超える遅れのため除外しました。'],
  [/^([\d-]+) VIX 缺失。$/, 'VIX unavailable on $1.', 'VIX indisponible le $1.', '$1のVIXは欠損です。'],
  [/^行业数据缺失或两份行业文件不一致，行业全部写缺失。$/, 'Sector data missing or inconsistent across files. All sector values unavailable.', 'Données sectorielles absentes ou incohérentes entre fichiers. Toutes les valeurs sont indisponibles.', '業種データの欠落またはファイル間の不一致により、全業種が欠損です。'],
  [/^行业数据日期为 ([\d-]+)，与记录日 ([\d-]+) 不同；按精确日期取不到的写缺失。$/, 'Sector date $1 differs from record date $2. Values without an exact date match are unavailable.', 'La date sectorielle $1 diffère du relevé du $2. Les valeurs sans correspondance exacte sont indisponibles.', '業種データの日付$1と記録日$2が異なります。日付が一致しない値は欠損です。'],
  [/^([\d-]+) 标普收盘缺失。$/, 'S&P 500 close unavailable on $1.', 'Clôture du S&P 500 indisponible le $1.', '$1のS&P 500終値は欠損です。'],
]
export function systemText(text, lang, missing) {
  text = String(text).replace(/；高收益利差 [^。]*。$/, '。')
  if (text.startsWith('HY_OAS ')) return missing
  if (lang === 'zh') return text
  const index = { en: 1, fr: 2, ja: 3 }[lang]
  const fallback = ['','Translation unavailable.', 'Traduction indisponible.', '翻訳がありません。'][index]
  const translate = line => {
    if (lang === 'en' && line === 'W′ 今天亮 1 盏，至少 2 盏才触发。') return 'W′: 1 light on. At least 2 trigger a warning.'
    for (const rule of rules) {
      const match = rule[0].exec(line)
      if (!match) continue
      if (match.length === 7 && match.slice(1).some(x => !/^(缺失|[+-]?\d+(\.\d+)?%?)$/.test(x))) return fallback
      const result = line.replace(rule[0], rule[index]).replaceAll('缺失', missing)
      return lang === 'ja' ? result : result.replaceAll('、', ', ')
    }
    return fallback
  }
  return String(text).split(/(?<=。)(?=红灯在等待熄灭)/).map(translate).join(lang === 'ja' ? '' : ' ')
}
