sub init()
    m.video = m.top.findNode("video")
    m.subs = m.top.findNode("subs")
    m.hint = m.top.findNode("hint")
    m.hint.font = "font:MediumSystemFont"
    m.hint.font.size = 42
    m.video.notificationInterval = 0.1
    m.video.observeField("position", "onPosition")
    m.video.observeField("state", "onState")
    m.cues = []
    m.offset = 0.0
    m.ctl = ""
    m.shown = invalid
    m.task = invalid
    m.style = {size: 20.0, bg: 0.0, pos: 6.0, delay: 0.0}
    ' The video's position only arrives every few tenths of a second (and late): between
    ' updates, a clock carries it on, so a line appears on the frame it's due, not up to
    ' half a second later.
    m.clock = CreateObject("roTimeSpan")
    m.anchor = 0.0
    m.playing = false
    ' Lines are drawn ahead of time and kept (hidden) until they're due: building one takes
    ' the TV long enough to be seen as lag.
    m.cache = {}
    m.cache.SetModeCaseSensitive()
    m.cacheKeys = []
    m.current = invalid
    m.tick = m.top.findNode("tick")
    m.tick.observeField("fire", "render")
    m.tick.control = "start"
end sub

sub onPosition()
    p = m.video.position
    if m.playing
        guess = m.anchor + m.clock.TotalMilliseconds() / 1000.0
        d = p - guess
        ' Close to what the clock says: the report is a bit early or late, as they all are.
        ' Lean towards it gently, so the jitter averages out and a hiccup in the video is
        ' followed within a second or two. Far off (a skip): jump there.
        if d > -0.4 and d < 0.4 then p = guess + d * 0.15
    end if
    m.anchor = p
    m.clock.Mark()
end sub

sub onState()
    playing = (m.video.state = "playing")
    if playing <> m.playing
        m.anchor = m.video.position
        m.clock.Mark()
        m.playing = playing
    end if
end sub

' where the video is right now (seconds into what the TV was sent)
function videoTime() as float
    t = m.anchor
    if m.playing
        e = m.clock.TotalMilliseconds() / 1000.0
        if e > 2.0 then e = 2.0    ' no news for that long: something's wrong, don't run off
        t = t + e
    end if
    return t
end function

function num(v as dynamic, fallback as float) as float
    if v = invalid then return fallback
    if v = "" then return fallback
    return Val(v)
end function

sub onLaunch()
    a = m.top.launch
    if a <> invalid and a.u <> invalid then play(a)
end sub

sub onInput()
    a = m.top.input
    if a = invalid then return
    if a.u <> invalid
        play(a)
    else if a.op = "style"
        applyStyle(a)
    else if a.op = "cues"
        loadCues()
    end if
end sub

sub play(a as object)
    m.offset = num(a.o, 0.0)
    if a.c <> invalid then m.ctl = a.c
    c = CreateObject("roSGNode", "ContentNode")
    c.url = a.u
    c.streamFormat = "hls"
    if a.t <> invalid then c.title = a.t
    m.video.control = "stop"
    m.anchor = 0.0
    m.playing = false
    m.clock.Mark()
    m.video.content = c
    m.video.control = "play"
    m.video.setFocus(true)
    m.hint.visible = false
    m.cues = []
    applyStyle(a)
    loadCues()
end sub

sub applyStyle(a as object)
    s = m.style
    look = [s.size, s.bg, s.pos]
    s.size = num(a.size, s.size)
    s.bg = num(a.bg, s.bg)
    s.pos = num(a.pos, s.pos)
    s.delay = num(a.delay, s.delay)
    if look[0] <> s.size or look[1] <> s.bg or look[2] <> s.pos then clearDrawn()
    m.shown = invalid    ' redraw even if the same line is on screen
    render()
end sub

sub clearDrawn()
    m.subs.removeChildrenIndex(m.subs.getChildCount(), 0)
    m.cache = {}
    m.cache.SetModeCaseSensitive()
    m.cacheKeys = []
    m.current = invalid
    m.shown = invalid
end sub

sub loadCues()
    if m.ctl = "" then return
    if m.task <> invalid then m.task.control = "stop"
    m.task = CreateObject("roSGNode", "CuesTask")
    m.task.url = m.ctl + "/cues"
    m.task.observeField("cues", "onCues")
    m.task.control = "run"
end sub

sub onCues()
    m.cues = m.task.cues
    if m.cues = invalid then m.cues = []
    clearDrawn()
    render()
end sub

' ---- drawing: same maths as Projecter's burned-in subtitles (288-line canvas -> 1080 px)
sub render()
    t = m.offset + videoTime() - m.style.delay
    text = ""
    n = m.cues.Count()
    k = -1
    if n > 0
        lo = 0
        hi = n - 1
        k = -1
        while lo <= hi
            mid = Int((lo + hi) / 2)
            if m.cues[mid][0] <= t
                k = mid
                lo = mid + 1
            else
                hi = mid - 1
            end if
        end while
        i = k
        while i >= 0 and i > k - 4    ' overlapping cues: show them together
            c = m.cues[i]
            if c[1] > t
                if text = "" then text = c[2] else text = c[2] + Chr(10) + text
            end if
            i = i - 1
        end while
    end if
    changed = true
    if m.shown <> invalid
        if m.shown = text then changed = false
    end if
    if changed
        m.shown = text
        draw(text)
    else if k + 1 < n
        lineGroup(m.cues[k + 1][2])     ' get the next line ready before it's due
    end if
end sub

function makeLabel(text as string, px as integer, color as string) as object
    l = CreateObject("roSGNode", "Label")
    l.font = "font:MediumBoldSystemFont"
    l.font.size = px
    l.color = color
    l.text = text
    return l
end function

' too wide for the screen: break it at the space nearest the middle
function splitLine(line as string, px as integer) as object
    if makeLabel(line, px, "0xFFFFFFFF").boundingRect().width <= 1800 then return [line]
    half = Int(Len(line) / 2)
    for d = 0 to half
        if Mid(line, half + d + 1, 1) = " " then return [Left(line, half + d).Trim(), Mid(line, half + d + 2).Trim()]
        if half - d > 0 and Mid(line, half - d + 1, 1) = " " then return [Left(line, half - d).Trim(), Mid(line, half - d + 2).Trim()]
    end for
    return [line]
end function

sub draw(text as string)
    if m.current <> invalid then m.current.visible = false
    m.current = invalid
    if text = "" then return
    g = lineGroup(text)
    g.visible = true
    m.current = g
end sub

' the drawn (hidden) group for a line, made on first use; the last few are kept
function lineGroup(text as string) as object
    if m.cache.DoesExist(text) then return m.cache[text]
    g = CreateObject("roSGNode", "Group")
    g.visible = false
    build(g, text)
    m.subs.appendChild(g)
    m.cache[text] = g
    m.cacheKeys.Push(text)
    if m.cacheKeys.Count() > 8
        old = m.cacheKeys.Shift()
        og = m.cache[old]
        if og <> invalid and m.current <> invalid and og.isSameNode(m.current)
            m.cacheKeys.Push(old)   ' on screen right now: keep it, drop it another time
        else
            m.cache.Delete(old)
            if og <> invalid then m.subs.removeChild(og)
        end if
    end if
    return g
end function

sub build(g as object, text as string)
    if text = "" then return
    px = Int(m.style.size * 3.75 + 0.5)
    lines = []
    for each raw in text.Split(Chr(10))
        line = raw.Trim()
        if line <> ""
            for each part in splitLine(line, px)
                lines.Push(part)
            end for
        end if
    end for
    lineH = Int(px * 1.2)
    bottom = 1080 - Int((8 + m.style.pos / 100 * 230) * 3.75)
    y = bottom - lineH * lines.Count()
    boxed = m.style.bg > 0
    pad = 10
    for each line in lines
        lbl = makeLabel(line, px, "0xFFFFFFFF")
        r = lbl.boundingRect()
        x = Int((1920 - r.width) / 2)
        ty = y + Int((lineH - r.height) / 2)
        if boxed
            rect = CreateObject("roSGNode", "Rectangle")
            rect.color = "0x000000FF"
            rect.opacity = m.style.bg / 100
            rect.width = r.width + pad * 2
            rect.height = lineH
            rect.translation = [x - pad, y]
            g.appendChild(rect)
        else
            ' black outline + soft shadow, like the burned-in style
            for each o in [[-4, -4], [4, -4], [-4, 4], [4, 4], [0, -5], [0, 5], [-5, 0], [5, 0], [3, 6]]
                sh = makeLabel(line, px, "0x000000FF")
                sh.translation = [x + o[0], ty + o[1]]
                g.appendChild(sh)
            end for
        end if
        lbl.translation = [x, ty]
        g.appendChild(lbl)
        y = y + lineH
    end for
end sub
