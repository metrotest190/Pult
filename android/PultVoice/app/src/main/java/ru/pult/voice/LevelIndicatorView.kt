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
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

/**
 * Ретро-индикатор перемещения L: вертикальный ползунок в бакелитовом корпусе
 * с латунной рамкой, состаренной бумажной шкалой, стеклом и плавным ходом
 * бегунка на пружине. Заполнение идёт снизу вверх по диапазону
 * [minValue]..[maxValue]; для −300…+300 мм середина шкалы — ноль.
 * null — данных нет: бегунок скрыт, вместо числа прочерк.
 */
class LevelIndicatorView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
) : View(context, attrs) {

    private val dm = resources.displayMetrics
    private val dp = dm.density
    private val sp = dm.scaledDensity

    private var minValue = -300f
    private var maxValue = 300f
    private var titleText = ""
    private var gaugeLabel = "L"
    private var unit = "мм"
    private var accentColor = 0xFF1B5E9B.toInt()
    private var valueDecimals = 1
    private var value: Float? = null

    // Пружина бегунка: положение — доля шкалы 0..1, скорость — доля/с.
    private var knobPos = 0.5f
    private var knobVel = 0f
    private var knobInit = false
    private var lastAnimNs = 0L

    private val serifBold = Typeface.create(Typeface.SERIF, Typeface.BOLD)

    private val shadowPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val bodyPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val brassPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val facePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val shadePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val stainPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val edgeShadePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
    }
    private val rimPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
    }
    private val screwPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val slotPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val groovePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val tickPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.BUTT
        color = 0xFF211910.toInt()
    }
    private val redPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.BUTT
        color = 0xFFA62A1B.toInt()
    }
    private val labelPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 11f * sp
        textAlign = Paint.Align.LEFT
        color = 0xFF211910.toInt()
        typeface = serifBold
    }
    private val titlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 15f * sp
        textAlign = Paint.Align.CENTER
        color = 0xFF5A4636.toInt()
        typeface = serifBold
    }
    private val valuePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        textSize = 24f * sp
        textAlign = Paint.Align.CENTER
        typeface = serifBold
    }
    private val knobBodyPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val knobFacePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val knobEdgePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
    }
    private val knobRibPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 1.4f * dp
        color = Color.argb(150, 0, 0, 0)
    }
    private val knobRibLightPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 0.8f * dp
        color = Color.argb(38, 255, 255, 255)
    }
    private val indexPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeCap = Paint.Cap.ROUND
        strokeWidth = 2.2f * dp
    }
    private val pointerPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val glassPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }

    private val housingRect = RectF()
    private val brassRect = RectF()
    private val faceRect = RectF()
    private val knobRect = RectF()
    private val insetRect = RectF()
    private val faceClip = Path()
    private val pointerPath = Path()

    fun configure(
        minValue: Float,
        maxValue: Float,
        title: String,
        label: String,
        unit: String,
        accentColor: Int,
        valueDecimals: Int = 1,
    ) {
        this.minValue = minValue
        this.maxValue = maxValue
        this.titleText = title
        this.gaugeLabel = label
        this.unit = unit
        this.accentColor = accentColor
        this.valueDecimals = valueDecimals
        valuePaint.color = accentColor
        indexPaint.color = accentColor
        pointerPaint.color = accentColor
        invalidate()
    }

    fun setValue(v: Float?) {
        if (value == v) return
        val hadValue = value != null
        value = v
        if (v == null) {
            knobInit = false
            knobVel = 0f
            lastAnimNs = 0L
        } else if (!hadValue || !knobInit) {
            knobInit = true
            knobPos = 0.5f
            knobVel = 0f
            lastAnimNs = 0L
        }
        invalidate()
    }

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0f || h <= 0f) return

        val gap = 8f * dp
        val titleH = titlePaint.fontMetrics.descent - titlePaint.fontMetrics.ascent
        val valueH = valuePaint.fontMetrics.descent - valuePaint.fontMetrics.ascent

        val housingW = min(w - 24f * dp, 196f * dp)
        val availableH = h - titleH - valueH - 2f * gap - 10f * dp
        val housingH = max(120f * dp, min(availableH, 214f * dp))
        val contentH = titleH + gap + housingH + gap + valueH
        val top = (h - contentH) / 2f

        canvas.drawText(titleText, w / 2f, top - titlePaint.fontMetrics.ascent, titlePaint)

        val left = (w - housingW) / 2f
        val housingTop = top + titleH + gap
        housingRect.set(left, housingTop, left + housingW, housingTop + housingH)
        drawHousing(canvas, housingRect)

        val bezelW = 8.5f * dp
        val brassW = 5f * dp
        brassRect.set(
            housingRect.left + bezelW, housingRect.top + bezelW,
            housingRect.right - bezelW, housingRect.bottom - bezelW,
        )
        faceRect.set(
            brassRect.left + brassW, brassRect.top + brassW,
            brassRect.right - brassW, brassRect.bottom - brassW,
        )

        drawFace(canvas, faceRect)

        faceClip.reset()
        faceClip.addRoundRect(faceRect, 4f * dp, 4f * dp, Path.Direction.CW)
        canvas.save()
        canvas.clipPath(faceClip)

        drawScale(canvas, faceRect)

        val v = value
        if (v != null && knobInit) {
            stepKnob(valueFraction(v))
            drawKnob(canvas, faceRect, knobPos)
        }

        drawGlass(canvas, faceRect)
        canvas.restore()

        edgeShadePaint.color = Color.argb(80, 30, 20, 10)
        edgeShadePaint.strokeWidth = 1.3f * dp
        canvas.drawRoundRect(faceRect, 4f * dp, 4f * dp, edgeShadePaint)

        val readoutTop = housingRect.bottom + gap
        val readoutCenter = (readoutTop + (h - 4f * dp)) / 2f
        valuePaint.color = if (v == null) 0xFF8A7A66.toInt() else accentColor
        val valueText = if (v == null) "$gaugeLabel = —"
            else "$gaugeLabel = ${formatValue(v)} $unit"
        val valueBaseline = readoutCenter -
            (valuePaint.fontMetrics.ascent + valuePaint.fontMetrics.descent) / 2f
        canvas.drawText(valueText, w / 2f, valueBaseline, valuePaint)
    }

    private fun drawHousing(canvas: Canvas, rect: RectF) {
        val corner = 14f * dp
        shadowPaint.color = Color.argb(48, 0, 0, 0)
        insetRect.set(rect.left + 1.5f * dp, rect.top + 5f * dp,
            rect.right + 1.5f * dp, rect.bottom + 5f * dp)
        canvas.drawRoundRect(insetRect, corner + 2f * dp, corner + 2f * dp, shadowPaint)
        shadowPaint.color = Color.argb(28, 0, 0, 0)
        insetRect.set(rect.left, rect.top + 8f * dp, rect.right, rect.bottom + 8f * dp)
        canvas.drawRoundRect(insetRect, corner, corner, shadowPaint)

        bodyPaint.shader = LinearGradient(
            rect.left, rect.top, rect.right, rect.bottom,
            intArrayOf(
                0xFF5D5A54.toInt(), 0xFF2C2926.toInt(),
                0xFF0B0A09.toInt(), 0xFF1B1917.toInt(),
            ),
            floatArrayOf(0f, 0.35f, 0.8f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRoundRect(rect, corner, corner, bodyPaint)

        rimPaint.color = Color.argb(42, 255, 255, 255)
        rimPaint.strokeWidth = 1.8f * dp
        insetRect.set(rect.left + 2f * dp, rect.top + 2f * dp,
            rect.right - 2f * dp, rect.bottom - 2f * dp)
        canvas.drawRoundRect(insetRect, corner - 2f * dp, corner - 2f * dp, rimPaint)

        brassPaint.shader = LinearGradient(
            rect.left, rect.top, rect.right, rect.bottom,
            intArrayOf(
                0xFF5F461B.toInt(), 0xFFD8B45E.toInt(), 0xFF8C6A2A.toInt(),
                0xFFF2D58A.toInt(), 0xFF4B3410.toInt(),
            ),
            floatArrayOf(0f, 0.25f, 0.5f, 0.75f, 1f),
            Shader.TileMode.CLAMP,
        )
        insetRect.set(rect.left + 8.5f * dp, rect.top + 8.5f * dp,
            rect.right - 8.5f * dp, rect.bottom - 8.5f * dp)
        canvas.drawRoundRect(insetRect, 8f * dp, 8f * dp, brassPaint)

        // Винты на бакелитовом ободке: два сверху и два снизу.
        drawScrew(canvas, rect.left + 24f * dp, rect.top + 4.7f * dp)
        drawScrew(canvas, rect.right - 24f * dp, rect.top + 4.7f * dp)
        drawScrew(canvas, rect.left + 24f * dp, rect.bottom - 4.7f * dp)
        drawScrew(canvas, rect.right - 24f * dp, rect.bottom - 4.7f * dp)
    }

    private fun drawScrew(canvas: Canvas, sx: Float, sy: Float) {
        screwPaint.shader = RadialGradient(
            sx - 0.8f * dp, sy - 0.8f * dp, 3.4f * dp,
            intArrayOf(0xFFE6D3A3.toInt(), 0xFF6B5630.toInt(), 0xFF2A2114.toInt()),
            floatArrayOf(0f, 0.55f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawCircle(sx, sy, 2.4f * dp, screwPaint)
        rimPaint.color = Color.argb(150, 24, 17, 8)
        rimPaint.strokeWidth = 1f * dp
        val dx = 1.8f * dp
        val dy = 0.8f * dp
        canvas.drawLine(sx - dx, sy - dy, sx + dx, sy + dy, rimPaint)
    }

    private fun drawFace(canvas: Canvas, rect: RectF) {
        val corner = 4f * dp
        facePaint.shader = LinearGradient(
            rect.left, rect.top, rect.right, rect.bottom,
            intArrayOf(
                0xFFFCF3E0.toInt(), 0xFFF3E5C9.toInt(),
                0xFFE5D0AC.toInt(), 0xFFCDB184.toInt(),
            ),
            floatArrayOf(0f, 0.4f, 0.78f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRoundRect(rect, corner, corner, facePaint)

        stainPaint.color = Color.argb(14, 120, 78, 34)
        canvas.drawOval(
            rect.left + rect.width() * 0.05f, rect.top + rect.height() * 0.10f,
            rect.left + rect.width() * 0.72f, rect.top + rect.height() * 0.62f, stainPaint,
        )
        canvas.drawOval(
            rect.left + rect.width() * 0.35f, rect.top + rect.height() * 0.48f,
            rect.left + rect.width() * 0.98f, rect.top + rect.height() * 0.96f, stainPaint,
        )

        shadePaint.shader = LinearGradient(
            rect.left, rect.top, rect.left, rect.bottom,
            intArrayOf(
                Color.argb(55, 35, 20, 5), Color.argb(0, 35, 20, 5),
                Color.argb(0, 35, 20, 5), Color.argb(55, 35, 20, 5),
            ),
            floatArrayOf(0f, 0.14f, 0.86f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRoundRect(rect, corner, corner, shadePaint)
    }

    private fun drawScale(canvas: Canvas, face: RectF) {
        val faceW = face.width()
        val faceH = face.height()
        val slotX = face.left + faceW * 0.40f
        val slotTop = face.top + 20f * dp
        val slotBottom = face.bottom - 20f * dp
        val trackH = slotBottom - slotTop
        val tickStartX = slotX + 29f * dp
        val span = maxValue - minValue
        if (span <= 0f || trackH <= 0f) return

        fun yOf(v: Float): Float {
            val f = ((v - minValue) / span).coerceIn(0f, 1f)
            return slotBottom - trackH * f
        }

        // Красные зоны у концов шкалы (|L| > 250 мм).
        redPaint.strokeWidth = 3f * dp
        canvas.drawLine(tickStartX - 3f * dp, yOf(maxValue), tickStartX - 3f * dp, yOf(250f), redPaint)
        canvas.drawLine(tickStartX - 3f * dp, yOf(-250f), tickStartX - 3f * dp, yOf(minValue), redPaint)

        // Деления: 25 шагов по 25 мм; крупные — через 4 шага (100 мм).
        val tickSteps = 24
        for (k in 0..tickSteps) {
            val v = minValue + span * k / tickSteps
            val y = yOf(v)
            val major = k % 4 == 0
            val medium = k % 2 == 0
            val len = when {
                major -> 11f * dp
                medium -> 7f * dp
                else -> 4f * dp
            }
            tickPaint.strokeWidth = when {
                major -> 2.2f * dp
                medium -> 1.4f * dp
                else -> 1f * dp
            }
            canvas.drawLine(tickStartX, y, tickStartX + len, y, tickPaint)
            if (major) {
                val label = formatTick(v)
                val baseline = y - (labelPaint.ascent() + labelPaint.descent()) / 2f
                canvas.drawText(label, tickStartX + 15f * dp, baseline, labelPaint)
            }
        }

        // Нулевая отметка крупнее и жирнее.
        tickPaint.strokeWidth = 3f * dp
        val zeroY = yOf(0f)
        canvas.drawLine(tickStartX - 2f * dp, zeroY, tickStartX + 14f * dp, zeroY, tickPaint)

        // Латунная рамка паза и тёмный канал.
        val gateHalf = 9f * dp
        insetRect.set(
            slotX - gateHalf, slotTop - 7f * dp,
            slotX + gateHalf, slotBottom + 7f * dp,
        )
        brassPaint.shader = LinearGradient(
            insetRect.left, insetRect.top, insetRect.right, insetRect.bottom,
            intArrayOf(
                0xFFD8B45E.toInt(), 0xFF8C6A2A.toInt(),
                0xFFF2D58A.toInt(), 0xFF5F461B.toInt(),
            ),
            floatArrayOf(0f, 0.35f, 0.7f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRoundRect(insetRect, 7f * dp, 7f * dp, brassPaint)

        slotPaint.shader = LinearGradient(
            slotX - 6f * dp, 0f, slotX + 6f * dp, 0f,
            intArrayOf(
                0xFF080706.toInt(), 0xFF2B2620.toInt(),
                0xFF1C1814.toInt(), 0xFF070605.toInt(),
            ),
            floatArrayOf(0f, 0.35f, 0.65f, 1f),
            Shader.TileMode.CLAMP,
        )
        insetRect.set(
            slotX - gateHalf + 2.5f * dp, slotTop - 4.5f * dp,
            slotX + gateHalf - 2.5f * dp, slotBottom + 4.5f * dp,
        )
        canvas.drawRoundRect(insetRect, 5f * dp, 5f * dp, slotPaint)

        groovePaint.color = 0xFF050404.toInt()
        insetRect.set(
            slotX - 2.2f * dp, slotTop - 2f * dp,
            slotX + 2.2f * dp, slotBottom + 2f * dp,
        )
        canvas.drawRoundRect(insetRect, 2f * dp, 2f * dp, groovePaint)
    }

    private fun drawKnob(canvas: Canvas, face: RectF, position: Float) {
        val faceW = face.width()
        val slotX = face.left + faceW * 0.40f
        val slotTop = face.top + 20f * dp
        val slotBottom = face.bottom - 20f * dp
        val y = slotBottom - (slotBottom - slotTop) * position.coerceIn(0f, 1f)
        val halfW = 20f * dp
        val halfH = 12.5f * dp

        // Тень бегунка на бумаге и пазе.
        insetRect.set(slotX - halfW + 2f * dp, y - halfH + 3.5f * dp,
            slotX + halfW + 2f * dp, y + halfH + 3.5f * dp)
        shadowPaint.color = Color.argb(78, 0, 0, 0)
        canvas.drawRoundRect(insetRect, 6f * dp, 6f * dp, shadowPaint)

        knobRect.set(slotX - halfW, y - halfH, slotX + halfW, y + halfH)
        knobBodyPaint.shader = LinearGradient(
            slotX - halfW, y - halfH, slotX + halfW, y + halfH,
            intArrayOf(
                0xFF625D56.toInt(), 0xFF2C2824.toInt(),
                0xFF0D0B0A.toInt(), 0xFF211D19.toInt(),
            ),
            floatArrayOf(0f, 0.32f, 0.8f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRoundRect(knobRect, 6f * dp, 6f * dp, knobBodyPaint)

        knobEdgePaint.strokeWidth = 1.5f * dp
        knobEdgePaint.shader = LinearGradient(
            slotX - halfW, y - halfH, slotX + halfW, y + halfH,
            intArrayOf(
                0xFF5F461B.toInt(), 0xFFD8B45E.toInt(),
                0xFF8C6A2A.toInt(), 0xFFF2D58A.toInt(), 0xFF4B3410.toInt(),
            ),
            floatArrayOf(0f, 0.25f, 0.5f, 0.75f, 1f),
            Shader.TileMode.CLAMP,
        )
        insetRect.set(knobRect.left + 0.8f * dp, knobRect.top + 0.8f * dp,
            knobRect.right - 0.8f * dp, knobRect.bottom - 0.8f * dp)
        canvas.drawRoundRect(insetRect, 5.4f * dp, 5.4f * dp, knobEdgePaint)

        insetRect.set(slotX - 15f * dp, y - 8.5f * dp, slotX + 15f * dp, y + 8.5f * dp)
        knobFacePaint.shader = LinearGradient(
            slotX, y - 8.5f * dp, slotX, y + 8.5f * dp,
            intArrayOf(0xFF1B1815.toInt(), 0xFF3A342E.toInt(), 0xFF15120F.toInt()),
            floatArrayOf(0f, 0.5f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRoundRect(insetRect, 4f * dp, 4f * dp, knobFacePaint)

        // Рифление бегунка.
        for (dy in floatArrayOf(-6f, 6f)) {
            val ribY = y + dy * dp
            canvas.drawLine(slotX - 12f * dp, ribY, slotX + 12f * dp, ribY, knobRibPaint)
            canvas.drawLine(slotX - 12f * dp, ribY - 1.2f * dp,
                slotX + 12f * dp, ribY - 1.2f * dp, knobRibLightPaint)
        }

        // Цветная линия-указатель по центру бегунка.
        indexPaint.color = accentColor
        canvas.drawLine(slotX - 17f * dp, y, slotX + 17f * dp, y, indexPaint)

        // Стрелка-указатель вправо, к шкале.
        pointerPath.reset()
        pointerPath.moveTo(slotX + halfW + 6.5f * dp, y)
        pointerPath.lineTo(slotX + halfW + 0.5f * dp, y - 4.5f * dp)
        pointerPath.lineTo(slotX + halfW + 0.5f * dp, y + 4.5f * dp)
        pointerPath.close()
        pointerPaint.color = accentColor
        canvas.drawPath(pointerPath, pointerPaint)
    }

    private fun drawGlass(canvas: Canvas, rect: RectF) {
        glassPaint.shader = LinearGradient(
            rect.left, rect.top, rect.right, rect.bottom,
            intArrayOf(
                Color.argb(60, 255, 255, 255),
                Color.argb(18, 255, 255, 255),
                Color.argb(0, 255, 255, 255),
                Color.argb(0, 255, 255, 255),
            ),
            floatArrayOf(0f, 0.35f, 0.7f, 1f),
            Shader.TileMode.CLAMP,
        )
        canvas.drawRect(rect, glassPaint)

        rimPaint.color = Color.argb(50, 255, 255, 255)
        rimPaint.strokeWidth = 1.6f * dp
        insetRect.set(rect.left + 3f * dp, rect.top + 3f * dp,
            rect.right - 3f * dp, rect.bottom - 3f * dp)
        canvas.drawRoundRect(insetRect, 3f * dp, 3f * dp, rimPaint)
    }

    private fun stepKnob(target: Float) {
        val now = System.nanoTime()
        if (lastAnimNs == 0L) lastAnimNs = now
        var dt = (now - lastAnimNs) / 1_000_000_000f
        lastAnimNs = now
        if (dt > 0.05f) dt = 0.05f
        if (dt > 0f) {
            val stiffness = 140f
            val damping = 15f
            val accel = (target - knobPos) * stiffness - knobVel * damping
            knobVel += accel * dt
            knobPos += knobVel * dt
            if (knobPos < 0f) {
                knobPos = 0f
                knobVel = 0f
            } else if (knobPos > 1f) {
                knobPos = 1f
                knobVel = 0f
            }
        }
        if (abs(target - knobPos) > 0.0006f || abs(knobVel) > 0.004f) {
            postInvalidateOnAnimation()
        } else {
            knobPos = target
            knobVel = 0f
            lastAnimNs = 0L
        }
    }

    private fun valueFraction(v: Float): Float {
        val span = maxValue - minValue
        if (span <= 0f) return 0.5f
        return ((v - minValue) / span).coerceIn(0f, 1f)
    }

    private fun formatTick(v: Float): String {
        if (abs(v) < 0.5f) return "0"
        return String.format(Locale.US, "%.0f", v)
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
