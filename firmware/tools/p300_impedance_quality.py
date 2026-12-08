"""Shared conservative contact-impedance assessment for UI, JSON and BIAS."""
from dataclasses import dataclass
import math

try:
    from .p300_impedance import ImpedanceModelStatus, ImpedanceReason
except ImportError:
    from p300_impedance import ImpedanceModelStatus, ImpedanceReason


@dataclass(frozen=True)
class ContactAssessment:
    state: str
    quality: str
    value_ohm: float | None = None
    lower_ohm: float | None = None
    upper_ohm: float | None = None
    reliable: bool = False
    reason: str = ""
    color: str = "#b23a48"


REASONS = {
    ImpedanceReason.OPEN: "开路",
    ImpedanceReason.CLIPPED: "接近满量程/削顶",
    ImpedanceReason.LOW_SIGNAL: "激励响应不足",
    ImpedanceReason.UNSTABLE: "多窗不稳定",
    ImpedanceReason.BACKGROUND: "同频背景过大或变化",
    ImpedanceReason.TIMING: "采样时基异常",
    ImpedanceReason.FIT: "拟合失败",
    ImpedanceReason.MODEL: "超出输入模型范围",
    ImpedanceReason.DC_UNSTABLE: "直流导联状态抖动",
    ImpedanceReason.ENHANCED: "6/24 nA响应不一致",
}


def assess_impedance(result, calibration, channel: int) -> ContactAssessment:
    bit = 1 << channel
    if int(result.status) != 0:
        return ContactAssessment("失败", "无效", reason=result.status.name)
    if not result.tested_mask & bit:
        return ContactAssessment("未测试", "--", color="#555b66")
    if result.version == 3:
        clean_peers = any(i != channel and result.valid_mask & (1 << i) and
                          not result.common_mask & (1 << i) and result.dc_votes(i) <= 1 for i in range(8))
        votes = result.dc_votes(channel)
        detail = f"DC告警 {votes}/5；"
        if result.group_uncertain or not result.diagnostic_bias_mask:
            why = "BIAS已关闭，未验证独立回流" if not result.diagnostic_bias_mask else "多路异常，缺少可信的正常对照"
            return ContactAssessment("整体不可判", "不可定位", reason=detail+why, color="#9a7b16")
        if result.common_mask & bit:
            return ContactAssessment("共同响应", "不可定位", reason=detail+"未激励通道也出现可比响应", color="#9a7b16")
        if not result.valid_mask & bit:
            ac_reason = result.reasons[channel] & ~int(ImpedanceReason.OPEN | ImpedanceReason.DC_UNSTABLE)
            if (votes >= 4 and result.recheck_mask & bit and ac_reason == ImpedanceReason.MODEL and
                    clean_peers):
                return ContactAssessment("疑似高阻/脱落", "单路复核", reason=detail+"激励响应超出模型范围")
            why = "；".join(text for flag,text in REASONS.items() if ac_reason & flag)
            return ContactAssessment("无法判定", "AC不可信", reason=detail+(why or "未取得可信交流响应"))
    if result.version < 3 and result.open_mask & bit:
        return ContactAssessment("开路", "不可信", reason="旧协议仅报告DC开路告警，未对该通道做独立交流复核")
    if int(result.flags) & 7 != 7:
        return ContactAssessment("无效", "不可信", reason="缺少DC、AC或背景测量")
    if result.version == 1 and int(result.flags) & 8:
        return ContactAssessment("削顶", "不可信", reason="旧版仅提供整包削顶标志")
    if result.version >= 2:
        reasons = result.reasons[channel]
        if result.version == 3:
            reasons &= ~int(ImpedanceReason.OPEN | ImpedanceReason.DC_UNSTABLE)
        if reasons & ImpedanceReason.DC_UNSTABLE:
            return ContactAssessment("不确定", "拒绝", reason="直流导联5次读数未达到4次一致", color="#9a7b16")
        if reasons or not result.valid_mask & bit or result.clipped_mask & bit:
            description = "；".join(text for flag, text in REASONS.items() if reasons & flag)
            return ContactAssessment("不可信", "拒绝", reason=description or "固件未确认有效")
        stability, uncertainty = result.stability[channel], result.uncertainty[channel]
        if any(v is None or not math.isfinite(v) or v < 0 for v in (stability, uncertainty)) or stability > .15 or uncertainty > .20:
            return ContactAssessment("不可信", "拒绝", reason="稳定度或测量误差未通过")
        if result.profile and result.enhanced[channel] not in (1, 2):
            return ContactAssessment("不可信", "拒绝", reason="增强检查状态异常")
    estimate = calibration.estimate(channel, result.nominal_ohm[channel], frequency_hz=result.frequency_hz)
    if estimate.model_status == ImpedanceModelStatus.OUT_OF_RANGE:
        return ContactAssessment("超量程", "不可信", reason="超出RC模型反演范围")
    if estimate.model_status == ImpedanceModelStatus.CLAMPED_LOW:
        return ContactAssessment("低于分辨限", "不确定", reason="扣除板载串联阻抗后不足以分辨；不作零阻抗判定", color="#9a7b16")
    if estimate.model_status != ImpedanceModelStatus.OK or estimate.display_ohm is None:
        return ContactAssessment("无效", "不可信", reason="缺少有效阻抗或校准参数异常")
    value = estimate.display_ohm
    if result.version < 2:
        return ContactAssessment("旧版估算", "未验证", value_ohm=value,
            reason="旧固件缺少逐路质量信息；不用于自动BIAS推荐", color="#9a7b16")
    # Current ±20% and twice the fitted error form a grading guard band,
    # not a confidence interval for all hardware/electrode errors.
    raw = result.nominal_ohm[channel]
    lower = calibration.estimate(channel, raw * max(0, 1-2*uncertainty)/1.2,
                                 frequency_hz=result.frequency_hz)
    upper = calibration.estimate(channel, raw * (1+2*uncertainty)/.8,
                                 frequency_hz=result.frequency_hz)
    lo = lower.display_ohm
    hi = upper.display_ohm
    if result.version == 3 and votes >= 2:
        suspect = (votes >= 4 and lo is not None and lo > 50_000 and
                   clean_peers)
        return ContactAssessment("疑似高阻/脱落" if suspect else "DC告警，AC可测", "单路复核",
            value_ohm=value, lower_ohm=lo, upper_ohm=hi, reason=detail+"仅为交流估值，不用于BIAS推荐", color="#9a7b16")
    if lo is None or hi is None:
        return ContactAssessment("临界", "模型边界", value_ohm=value,
            reason="误差保护范围越过模型量程", color="#9a7b16")
    if hi < 10_000:
        state, color = "良好", "#287a4d"
    elif lo >= 10_000 and hi <= 50_000:
        state, color = "可用", "#9a7b16"
    elif lo > 50_000:
        state, color = "偏高", "#b5651d"
    else:
        state, color = "临界", "#9a7b16"
    quality = "通过"
    reason = "标称电流/输入RC模型估算；保护范围不代表绝对精度"
    if result.profile:
        quality = "增强通过" if result.enhanced[channel] == 1 else "标准通过"
        reason += "；" + ("6/24 nA一致" if result.enhanced[channel] == 1 else "低档不可确认，增强检查未完成")
    return ContactAssessment(state, quality, value, lo, hi, True, reason, color)
