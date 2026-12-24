package ru.pult.voice

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RadialGradient
import android.graphics.RectF
import android.graphics.Shader
import android.graphics.Typeface
import android.util.AttributeSet
import android.view.View
import java.util.Locale
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sin

/**
 * Ретро-стрелочный индикатор силы F: аналоговый прибор в бакелитовом корпусе
 * с латунным ободком, бумажной шкалой, красными зонами перегрузки, стеклом
 * и стрелкой на пружине. Значение на шкале — в единицах [minValue]..[maxValue].
 *
 * null — данных нет: стрелка скрыта, вместо числа прочерк.
 */
class GaugeView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : View(context, attrs) {

    private val dm = resources.displayMetrics
    private val dp = dm.density
    private val sp = dm.scaledDensity

    private var minValue = -150f
    private var maxValue = 150f
    private var startAngle = 135f
    private var sweepAngle = 270f
    private var tickCount = 6
    private var labelDecimals = 0
    private var valueDecimals = 1
    private var titleText = ""
    private var gaugeLabel = "F"
    private var unit = "мН"
    private var accentColor = 0xFFB5470B.toInt()
    private var value: Float? = null

    // Пружина стрелки: положение — доля шкалы 0..1, скорость — доля/с.
    private var needlePos = 0.5f
    private var needleVel = 0f
    private var needleInit = false
    private var lastAnimNs = 0L

    private val serifBold = Typeface.create(Typeface.SERIF, Typeface.BOLD)
    private val serifBoldItalic = Typeface.create(Typeface.SERIF, Typeface.BOLD_ITALIC)

    private val shadowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val bezelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val metalPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val facePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val shadePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val stainPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val arcPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.BUTT
    }
    private val redPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.BUTT
        color = 0xFFA62A1B.toInt()
    }
    private val tickPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.BUTT
        color = 0xFF211910.toInt()
    }
    private val rimPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
    }
    private val screwPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val slotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 1.2f * dp
        color = 0xCC1A1308.toInt()
    }
    private val slotLightPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 0.6f * dp
        color = 0x66FFFFFF
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 12f * sp
        textAlign = Paint.Align.CENTER
        color = 0xFF211910.toInt()
        typeface = serifBold
    }
    private val titlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 11f * sp
        textAlign = Paint.Align.CENTER
        color = 0xCC2A1F14.toInt()
        typeface = serifBold
    }
    private val bigLetterPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 30f * sp
        textAlign = Paint.Align.CENTER
        color = 0xFF2B2118.toInt()
        typeface = serifBoldItalic
    }
    private val unitPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 13f * sp
        textAlign = Paint.Align.LEFT
        color = 0xFF2B2118.toInt()
        typeface = serifBold
    }
    private val valuePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 24f * sp
        textAlign = Paint.Align.CENTER
        typeface = serifBold
    }
    private val needleShadowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 3.2f * dp
        color = 0x45000000
    }
    private val tailPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 5f * dp
        color = 0xFF17130F.toInt()
    }
    private val needlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
        color = 0xFF15120F.toInt()
    }
    private val needleTipPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
    }
    private val needleGlintPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 0.7f * dp
        color = 0x40FFFFFF
    }
    private val hubPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val hubCapPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val hubSlotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 1.2f * dp
        color = 0xCC151006.toInt()
    }
    private val glassPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val edgePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        color = 0x66000000
    }

    private val scaleRect = RectF()
    private val ringRect = RectF()
    private val dialClip = Path()
    private val needlePath = Path()
    private val needleTipPath = Path()

    fun configure(
        minValue: Float,
        maxValue: Float,
        startAngle: Float,
        sweepAngle: Float,
        title: String,
        label: String,
        unit: String,
        accentColor: Int,
        tickCount: Int = 6,
        labelDecimals: Int = 0,
        valueDecimals: Int = 1,
    ) {
        this.minValue = minValue
        this.maxValue = maxValue
        this.startAngle = startAngle
        this.sweepAngle = sweepAngle
        this.titleText = title
        this.gaugeLabel = label
        this.unit = unit
        this.accentColor = accentColor
        this.tickCount = tickCount
        this.labelDecimals = labelDecimals
        this.valueDecimals = valueDecimals
        valuePaint.color = accentColor
        needleTipPaint.color = accentColor
        invalidate()
    }

    fun setValue(v: Float?) {
        if (value == v) return
        val hadValue = value != null
        value = v
        if (v == null) {
            needleInit = false
            needleVel = 0f
            lastAnimNs = 0L
        } else if (!hadValue || !needleInit) {
            needleInit = true
            needlePos = 0.5f
            needleVel = 0f
            lastAnimNs = 0L
        }
        invalidate()
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        val readoutH = 34f * dp
        val topMargin = 6f * dp
        val meterD = max(80f * dp, min(w - 18f * dp, h - readoutH - 14f * dp))
        val radius = meterD / 2f
        val cx = w / 2f
        val cy = topMargin + radius
        val bezelW = max(9f * dp, radius * 0.105f)
        val brassW = max(2f * dp, radius * 0.02f)
        val faceR = max(24f * dp, radius - bezelW - brassW)

        drawShadow(canvas, cx, cy, radius)
        drawBezel(canvas, cx, cy, radius, faceR, brassW)

        dialClip.reset()
        dialClip.addCircle(cx, cy, faceR, Path.Direction.CW)
        canvas.save()
        canvas.clipPath(dialClip)

        drawDialFace(canvas, cx, cy, faceR)
        drawDialPrinting(canvas, cx, cy, faceR)

        val v = value
        if (v != null && needleInit) {
            stepNeedle(valueFraction(v))
            drawNeedle(canvas, cx, cy, faceR)
        }

        drawGlass(canvas, cx, cy, faceR)
        canvas.restore()

        edgePaint.strokeWidth = 1.4f * dp
        canvas.drawCircle(cx, cy, faceR, edgePaint)

        val readoutTop = cy + radius + 2f * dp
        val readoutCenter = (readoutTop + (h - 4f * dp)) / 2f
        valuePaint.color = if (v == null) 0xFF8A7A66.toInt() else accentColor
        val valueText = if (v == null) "$gaugeLabel = —"
            else "$gaugeLabel = ${formatValue(v)} $unit"
        val valueBaseline = readoutCenter -
            (valuePaint.fontMetrics.ascent + valuePaint.fontMetrics.descent) / 2f
        canvas.drawText(valueText, cx, valueBaseline, valuePaint)
    }

    private fun drawShadow(canvas: Canvas, cx: Float, cy: Float, radius: Float) {
        shadowPaint.color = Color.argb(48, 0, 0, 0)
        canvas.drawCircle(cx + 1.5f * dp, cy + 5f * dp, radius + 1f * dp, shadowPaint)
        shadowPaint.color = Color.argb(28, 0, 0, 0)
        canvas.drawCircle(cx, cy + 9f * dp, radius - 2f * dp, shadowPaint)
    }

    private fun drawBezel(
        canvas: Canvas, cx: Float, cy: Float, radius: Float, faceR: Float, brassW: Float,
    ) {
        bezelPaint.shader = RadialGradient(
            cx - radius * 0.35f, cy - radius * 0.45f, radius * 1.75f,
            intArrayOf(
                0xFF5D5A54.toInt(), 0xFF2C2926.toInt(),
                0xFF0B0A09.toInt(), 0xFF1B1917.toInt(),
            ),
            floatArrayOf(0f, 0.35f, 0.8f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(cx, cy, radius, bezelPaint)

        rimPaint.color = Color.argb(46, 255, 255, 255)
        rimPaint.strokeWidth = 2f * dp
        ringRect.set(cx - radius + 3f * dp, cy - radius + 3f * dp,
            cx + radius - 3f * dp, cy + radius - 3f * dp)
        canvas.drawArc(ringRect, 198f, 68f, false, rimPaint)

        metalPaint.shader = LinearGradient(
            cx - radius, cy - radius, cx + radius, cy + radius,
            intArrayOf(
                0xFF5F461B.toInt(), 0xFFD8B45E.toInt(), 0xFF8C6A2A.toInt(),
                0xFFF2D58A.toInt(), 0xFF4B3410.toInt(),
            ),
            floatArrayOf(0f, 0.25f, 0.5f, 0.75f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(cx, cy, faceR + brassW, metalPaint)

        // Четыре винта на бакелитовом ободке.
        val screwRadius = (radius + faceR + brassW) / 2f
        for (deg in intArrayOf(45, 135, 225, 315)) {
            val a = Math.toRadians(deg.toDouble())
            val sx = cx + cos(a).toFloat() * screwRadius
            val sy = cy + sin(a).toFloat() * screwRadius
            screwPaint.shader = RadialGradient(
                sx - 1.1f * dp, sy - 1.1f * dp, 4.2f * dp,
                intArrayOf(0xFFE6D3A3.toInt(), 0xFF6B5630.toInt(), 0xFF2A2114.toInt()),
                floatArrayOf(0f, 0.55f, 1f),
                Shader.TileMode.CLAMP,
            )
            canvas.drawCircle(sx, sy, 3.2f * dp, screwPaint)
            val sa = a + 0.7
            val dx = cos(sa).toFloat() * 2.5f * dp
            val dy = sin(sa).toFloat() * 2.5f * dp
            canvas.drawLine(sx - dx, sy - dy, sx + dx, sy + dy, slotPaint)
            canvas.drawLine(
                sx - dx, sy - dy - 0.6f * dp, sx + dx, sy + dy - 0.6f * dp, slotLightPaint,
            )
        }
    }

    private fun drawDialFace(canvas: Canvas, cx: Float, cy: Float, faceR: Float) {
        facePaint.shader = RadialGradient(
            cx - faceR * 0.15f, cy - faceR * 0.2f, faceR * 1.28f,
            intArrayOf(
                0xFFFCF1DA.toInt(), 0xFFF3E3C3.toInt(),
                0xFFDDC397.toInt(), 0xFFB99664.toInt(),
            ),
            floatArrayOf(0f, 0.45f, 0.82f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(cx, cy, faceR, facePaint)

        // Лёгкие пятна старой бумаги.
        stainPaint.color = Color.argb(13, 120, 78, 34)
        canvas.drawOval(
            cx - faceR * 0.82f, cy - faceR * 0.35f,
            cx - faceR * 0.05f, cy + faceR * 0.55f, stainPaint,
        )
        canvas.drawOval(
            cx + faceR * 0.12f, cy + faceR * 0.05f,
            cx + faceR * 0.78f, cy + faceR * 0.7f, stainPaint,
        )

        shadePaint.shader = RadialGradient(
            cx, cy, faceR,
            intArrayOf(0x00000000, 0x00000000, 0x3D1A0F05),
            floatArrayOf(0f, 0.72f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(cx, cy, faceR, shadePaint)
    }

    private fun drawDialPrinting(canvas: Canvas, cx: Float, cy: Float, faceR: Float) {
        val span = maxValue - minValue
        if (span <= 0f) return
        val rScale = faceR * 0.69f
        scaleRect.set(cx - rScale, cy - rScale, cx + rScale, cy + rScale)

        fun angleOf(v: Float): Float {
            val f = ((v - minValue) / span).coerceIn(0f, 1f)
            return startAngle + sweepAngle * f
        }

        // Красные зоны перегрузки у концов шкалы (|F| > 100 мН).
        val redStart = 100f
        redPaint.strokeWidth = 5f * dp
        canvas.drawArc(scaleRect, angleOf(redStart), angleOf(maxValue) - angleOf(redStart),
            false, redPaint)
        canvas.drawArc(scaleRect, angleOf(minValue), angleOf(-redStart) - angleOf(minValue),
            false, redPaint)

        arcPaint.color = 0xFF1E1710.toInt()
        arcPaint.strokeWidth = 2.2f * dp
        canvas.drawArc(scaleRect, startAngle, sweepAngle, false, arcPaint)

        // Вторая тонкая дуга внутри — как на старых приборах.
        val rInner = rScale - 6f * dp
        ringRect.set(cx - rInner, cy - rInner, cx + rInner, cy + rInner)
        arcPaint.color = Color.argb(110, 30, 23, 16)
        arcPaint.strokeWidth = 1f * dp
        canvas.drawArc(ringRect, startAngle, sweepAngle, false, arcPaint)

        val rLabel = rScale + 15f * dp
        for (i in 0..tickCount) {
            val f = i.toFloat() / tickCount
            val angle = startAngle + sweepAngle * f
            val rad = Math.toRadians(angle.toDouble())
            val dx = cos(rad).toFloat()
            val dy = sin(rad).toFloat()

            tickPaint.strokeWidth = 2.4f * dp
            canvas.drawLine(
                cx + dx * (rScale - 11f * dp), cy + dy * (rScale - 11f * dp),
                cx + dx * (rScale + 7f * dp), cy + dy * (rScale + 7f * dp),
                tickPaint,
            )

            if (i < tickCount) {
                // Полушаг (25 мН) — среднее деление.
                val midF = (i + 0.5f) / tickCount
                val midAngle = startAngle + sweepAngle * midF
                val mr = Math.toRadians(midAngle.toDouble())
                val mdx = cos(mr).toFloat()
                val mdy = sin(mr).toFloat()
                tickPaint.strokeWidth = 1.6f * dp
                canvas.drawLine(
                    cx + mdx * (rScale - 8f * dp), cy + mdy * (rScale - 8f * dp),
                    cx + mdx * (rScale + 5f * dp), cy + mdy * (rScale + 5f * dp),
                    tickPaint,
                )

                // Мелкие деления: 5 интервалов на 50 мН, шаг 10 мН.
                tickPaint.strokeWidth = 1.1f * dp
                for (j in 1..4) {
                    if (j == 2 || j == 3) continue
                    val subF = (i + j / 5f) / tickCount
                    val subAngle = startAngle + sweepAngle * subF
                    val sr = Math.toRadians(subAngle.toDouble())
                    val sdx = cos(sr).toFloat()
                    val sdy = sin(sr).toFloat()
                    canvas.drawLine(
                        cx + sdx * (rScale - 5f * dp), cy + sdy * (rScale - 5f * dp),
                        cx + sdx * (rScale + 3f * dp), cy + sdy * (rScale + 3f * dp),
                        tickPaint,
                    )
                }
                // Четверть шага (12.5 и 37.5 мН) — короткие штрихи.
                tickPaint.strokeWidth = 1f * dp
                for (j in intArrayOf(2, 3)) {
                    val subF = (i + j / 5f) / tickCount
                    val subAngle = startAngle + sweepAngle * subF
                    val sr = Math.toRadians(subAngle.toDouble())
                    val sdx = cos(sr).toFloat()
                    val sdy = sin(sr).toFloat()
                    canvas.drawLine(
                        cx + sdx * (rScale - 4f * dp), cy + sdy * (rScale - 4f * dp),
                        cx + sdx * (rScale + 2f * dp), cy + sdy * (rScale + 2f * dp),
                        tickPaint,
                    )
                }
            }

            val tickValue = minValue + span * f
            val label = formatTick(tickValue)
            val lx = cx + dx * rLabel
            val ly = cy + dy * rLabel -
                (labelPaint.ascent() + labelPaint.descent()) / 2f
            canvas.drawText(label, lx, ly, labelPaint)
        }

        // Надписи в центре шкалы: название — в нижнем разрыве под осью,
        // где стрелка не проходит, чтобы не перекрывать буквы.
        val titleBaseline = cy + faceR * 0.40f
        canvas.drawText(titleText, cx, titleBaseline, titlePaint)

        val bigBaseline = cy - faceR * 0.18f
        canvas.drawText(gaugeLabel, cx - faceR * 0.08f, bigBaseline, bigLetterPaint)
        canvas.drawText(unit, cx + faceR * 0.10f, bigBaseline, unitPaint)
    }

    private fun drawNeedle(canvas: Canvas, cx: Float, cy: Float, faceR: Float) {
        val rScale = faceR * 0.69f
        val angle = startAngle + sweepAngle * needlePos.coerceIn(0f, 1f)
        val rad = Math.toRadians(angle.toDouble())
        val dx = cos(rad).toFloat()
        val dy = sin(rad).toFloat()
        val px = -dy
        val py = dx
        val tipLen = rScale + 2f * dp
        val tailLen = faceR * 0.20f
        val shadowX = 2.6f * dp
        val shadowY = 3.6f * dp

        // Тень стрелки на бумаге шкалы.
        canvas.drawLine(
            cx - dx * tailLen + shadowX, cy - dy * tailLen + shadowY,
            cx + dx * (tipLen - 3f * dp) + shadowX, cy + dy * (tipLen - 3f * dp) + shadowY,
            needleShadowPaint,
        )

        // Противовес.
        canvas.drawLine(cx, cy, cx - dx * tailLen, cy - dy * tailLen, tailPaint)

        // Сужающаяся чёрная лакированная стрелка.
        val halfBase = 2.2f * dp
        needlePath.reset()
        needlePath.moveTo(cx + px * halfBase, cy + py * halfBase)
        needlePath.lineTo(cx + dx * tipLen, cy + dy * tipLen)
        needlePath.lineTo(cx - px * halfBase, cy - py * halfBase)
        needlePath.close()
        canvas.drawPath(needlePath, needlePaint)

        // Красный кончик.
        val tipStart = tipLen * 0.80f
        val halfTipBase = 0.95f * dp
        needleTipPath.reset()
        needleTipPath.moveTo(cx + dx * tipStart + px * halfTipBase, cy + dy * tipStart + py * halfTipBase)
        needleTipPath.lineTo(cx + dx * tipLen, cy + dy * tipLen)
        needleTipPath.lineTo(cx + dx * tipStart - px * halfTipBase, cy + dy * tipStart - py * halfTipBase)
        needleTipPath.close()
        canvas.drawPath(needleTipPath, needleTipPaint)

        // Блик на стрелке.
        canvas.drawLine(
            cx + dx * 9f * dp + px * 0.7f * dp, cy + dy * 9f * dp + py * 0.7f * dp,
            cx + dx * (tipLen - 9f * dp) + px * 0.5f * dp,
            cy + dy * (tipLen - 9f * dp) + py * 0.5f * dp,
            needleGlintPaint,
        )

        // Латунная ось со шлицем.
        hubPaint.shader = RadialGradient(
            cx - 2f * dp, cy - 2.2f * dp, 10f * dp,
            intArrayOf(0xFFD8BE85.toInt(), 0xFF7A612F.toInt(), 0xFF2A2114.toInt()),
            floatArrayOf(0f, 0.55f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(cx, cy, 9f * dp, hubPaint)
        hubCapPaint.shader = RadialGradient(
            cx - 1.2f * dp, cy - 1.4f * dp, 5.6f * dp,
            intArrayOf(0xFFF0DDA8.toInt(), 0xFF8B6C2E.toInt(), 0xFF3A2A10.toInt()),
            floatArrayOf(0f, 0.55f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(cx, cy, 5.5f * dp, hubCapPaint)
        val sa = Math.toRadians(-35.0)
        val sx = cos(sa).toFloat() * 4.2f * dp
        val sy = sin(sa).toFloat() * 4.2f * dp
        canvas.drawLine(cx - sx, cy - sy, cx + sx, cy + sy, hubSlotPaint)
    }

    private fun drawGlass(canvas: Canvas, cx: Float, cy: Float, faceR: Float) {
        // Затемнение у края стекла.
        shadePaint.shader = RadialGradient(
            cx, cy, faceR,
            intArrayOf(0x00000000, 0x00000000, 0x4A140B03),
            floatArrayOf(0f, 0.78f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(cx, cy, faceR, shadePaint)

        // Диагональный блик стекла сверху слева.
        glassPaint.shader = LinearGradient(
            cx - faceR * 0.95f, cy - faceR * 0.95f,
            cx + faceR * 0.15f, cy + faceR * 0.15f,
            intArrayOf(
                Color.argb(70, 255, 255, 255),
                Color.argb(24, 255, 255, 255),
                Color.argb(0, 255, 255, 255),
            ),
            floatArrayOf(0f, 0.42f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(cx - faceR, cy - faceR, cx + faceR, cy + faceR, glassPaint)

        // Слабый отблеск снизу справа.
        glassPaint.shader = LinearGradient(
            cx + faceR * 0.20f, cy + faceR * 0.18f,
            cx + faceR * 0.92f, cy + faceR * 0.88f,
            intArrayOf(
                Color.argb(0, 255, 255, 255),
                Color.argb(20, 255, 255, 255),
                Color.argb(0, 255, 255, 255),
            ),
            floatArrayOf(0f, 0.5f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(cx - faceR, cy - faceR, cx + faceR, cy + faceR, glassPaint)

        rimPaint.color = Color.argb(64, 255, 255, 255)
        rimPaint.strokeWidth = 1.8f * dp
        ringRect.set(cx - faceR * 0.86f, cy - faceR * 0.86f,
            cx + faceR * 0.86f, cy + faceR * 0.86f)
        canvas.drawArc(ringRect, 196f, 62f, false, rimPaint)
    }

    private fun stepNeedle(target: Float) {
        val now = System.nanoTime()
        if (lastAnimNs == 0L) lastAnimNs = now
        var dt = (now - lastAnimNs) / 1_000_000_000f
        lastAnimNs = now
        if (dt > 0.05f) dt = 0.05f
        if (dt > 0f) {
            val stiffness = 140f
            val damping = 15f
            val accel = (target - needlePos) * stiffness - needleVel * damping
            needleVel += accel * dt
            needlePos += needleVel * dt
            if (needlePos < 0f) {
                needlePos = 0f
                needleVel = 0f
            } else if (needlePos > 1f) {
                needlePos = 1f
                needleVel = 0f
            }
        }
        if (abs(target - needlePos) > 0.0006f || abs(needleVel) > 0.004f) {
            postInvalidateOnAnimation()
        } else {
            needlePos = target
            needleVel = 0f
            lastAnimNs = 0L
        }
    }

    private fun valueFraction(v: Float): Float {
        val span = maxValue - minValue
        if (span <= 0f) return 0.5f
        return ((v - minValue) / span).coerceIn(0f, 1f)
    }

    private fun formatTick(v: Float): String {
        val threshold = 0.5f * Math.pow(10.0, -labelDecimals.toDouble()).toFloat()
        if (abs(v) < threshold) return "0"
        return String.format(Locale.US, "%.${labelDecimals}f", v)
    }

    private fun formatValue(v: Float): String {
        val threshold = 0.5f * Math.pow(10.0, -valueDecimals.toDouble()).toFloat()
        if (abs(v) < threshold) {
            return String.format(Locale.US, "%.${valueDecimals}f", 0f)
        }
        val text = String.format(Locale.US, "%.${valueDecimals}f", v)
        return if (v > 0f) "+$text" else text
    }
}
