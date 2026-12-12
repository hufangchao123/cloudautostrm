export type QuarkPresetKey = 'lan_remux' | 'anti_limit_302' | 'multi_wan_smooth'

export const QUARK_PRESETS: ReadonlyArray<{
  key: QuarkPresetKey
  title: string
  badge: string
  desc: string
}> = [
  {
    key: 'lan_remux',
    title: '家庭内网看 4K 原盘',
    badge: '画质无损',
    desc: '内网走原画保杜比/原盘音轨，外网自动切超清转码 302 省上行带宽',
  },
  {
    key: 'anti_limit_302',
    title: '防下载限速全转码 302',
    badge: '最省心推荐',
    desc: '内外网全走夸克/UC 云端转码真 302，零下载额度消耗、不占 NAS 带宽',
  },
  {
    key: 'multi_wan_smooth',
    title: '多人外网兼顾流畅',
    badge: '抗并发稳播',
    desc: '优先转码流降码率，降级走网页窗口反代避开单号 TV 异地多 IP 风控',
  },
]

export const QUARK_PLAY_MODE_GUIDES: Record<
  'all_streaming' | 'wan_streaming' | 'download',
  {
    title: string
    tags: { text: string; tone: 'emerald' | 'sky' | 'amber' }[]
    scenario: string
    pros: string
    cons: string
  }
> = {
  all_streaming: {
    title: '全场景转码 302（推荐）',
    tags: [
      { text: '省下载额度', tone: 'emerald' },
      { text: '不占 NAS 带宽', tone: 'sky' },
    ],
    scenario: '日常看剧/综艺/动漫，追求起播快、不被夸克/UC 下载额度限速，且不想消耗 NAS 上行流量。',
    pros: '内外网统一走夸克/UC TV method=streaming 真 302 直连，几乎不扣下载流量配额、不经 NAS 中转。',
    cons: '非原盘封装（部分杜比视界/无损全景声/多音轨/外挂内封字幕可能被云端转码精简）；极少数刚上传新片或 .iso 无转码流需靠下方兜底策略。',
  },
  wan_streaming: {
    title: '仅外网转码 302',
    tags: [
      { text: '内网杜比原盘', tone: 'emerald' },
      { text: '外网真 302', tone: 'sky' },
    ],
    scenario: '在家电视/Apple TV 用 Infuse/Kodi 看 4K REMUX 原盘，出门手机/平板外网追剧兼顾省流量。',
    pros: '内网（命中下方内网 CIDR）走原画流保留完整音轨字幕，外网自动切云端转码 302 避免卡顿与 NAS 上行打满。',
    cons: '内网播放原画仍计入下载通道额度（重度刷大体积原盘可能触发官方限速），需正确填写内网网段 CIDR。',
  },
  download: {
    title: '原画下载（传统）',
    tags: [
      { text: '杜比/原盘无损', tone: 'emerald' },
      { text: '会耗下载额度', tone: 'amber' },
    ],
    scenario: '极致画质党、家庭影音室高码率原盘/全景声，或云端尚未转码的蓝光 ISO/特殊封装资源。',
    pros: '100% 原始文件比特流，完整保留杜比视界、DTS-HD/TrueHD、多音轨与内封特效字幕。',
    cons: '消耗下载通道流量额度（超额后易限速）；若回退到网页接口反代，会占用 NAS 出口带宽。',
  },
}

export const QUARK_API_GUIDES: Record<
  'auto' | 'tv' | 'web',
  { title: string; scenario: string; pros: string; cons: string }
> = {
  auto: {
    title: '自动（TV 优先 · 推荐）',
    scenario: '绝大多数单人/家庭用户通用首选（同时覆盖夸克与 UC TV 302）。',
    pros: '账号已绑定 TV 扫码凭据时优先走 TV 接口拿免 Referer 高速真 302 直链，未绑或失效时自动平滑回退网页接口不中断。',
    cons: '多地多人共享同一个账号并发看原画时，TV 接口可能触发官方设备/IP 并发风控。',
  },
  tv: {
    title: '仅 TV API',
    scenario: '已完成夸克/UC TV 扫码授权，希望严格走 302 直连、彻底杜绝任何流量走 NAS 网页反代。',
    pros: '链接不强绑网页 Referer，播放器 302 直连成功率高、基本不占 NAS 带宽。',
    cons: '若账号 TV 凭据过期或未扫码则直接报错无回退；官方对单账号 TV 端异地多 IP 并发更敏感，多人共享建议配多账号负载均衡。',
  },
  web: {
    title: '仅网页反代',
    scenario: '未扫 TV 码（仅有网页 Cookie），或多人多地共享同一账号希望绕开 TV 端并发风控。',
    pros: '仅需普通网页 Cookie，多端通过 NAS 统一出口访问，规避单号异地多 IP 触发 TV 设备风控。',
    cons: '网页直链强制校验 Cookie 与 Referer，必须经 NAS 流式反代转发，会消耗 NAS 本地上下行带宽。',
  },
}

export const QUARK_TRANSPORT_GUIDES: Record<
  'auto' | 'proxy' | 'redirect',
  { title: string; scenario: string; pros: string; cons: string }
> = {
  auto: {
    title: '自动（推荐）',
    scenario: '默认最佳实践：智能区分接口特性与客户端兼容性。',
    pros: 'TV 直链自动 302 零中转，网页直链自动走 Range 窗口反代注入 Cookie/Referer + 片头缓存加速首帧。',
    cons: '不同账号类型行为略有差异（可在下方「播放记录」一眼看到实际命中的是 302 还是反代）。',
  },
  proxy: {
    title: '强制窗口反代',
    scenario: '播放器较挑剔（电视内置播放器/旧版 Kodi/浏览器网页播放），或多人异地共享需统一收口到 NAS 出口 IP。',
    pros: '兼容几乎全部播放器，支持片头片尾内存快缓与 Seek 加速，所有请求从 NAS 单 IP 发出减少多地风控。',
    cons: '视频流全程经过 NAS 转发，受 NAS 带宽与 CPU 约束，高码率 4K 多路并发时对带宽要求较高。',
  },
  redirect: {
    title: '强制 302 直链',
    scenario: '确定使用 TV API 且播放器支持 302 跳转（Infuse / VidHub / 爆米花 / MPV），希望 NAS 带宽占用绝对为 0。',
    pros: 'NAS 仅返回几百字节 302 跳转头，完全不中转媒体流，带宽零开销。',
    cons: '若上方取链接口落到网页接口，外部播放器因缺失 Cookie/Referer 极易直接 403 播不了。',
  },
}

export function parseCIDRText(text: string): string[] | null {
  const parts = String(text || '')
    .split(/[\r\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!parts.length) return null
  return Array.from(new Set(parts))
}
