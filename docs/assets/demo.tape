# Reproducible terminal demo for README.md (run: vhs docs/assets/demo.tape)
Output docs/assets/notedrop-demo.gif

Require notedrop

Set Shell "bash"
Set FontFamily "Menlo"
Set FontSize 14
Set Width 1220
Set Height 640
Set Padding 22
Set Margin 14
Set MarginFill "#040B08"
Set BorderRadius 10
Set WindowBar Colorful
Set Framerate 18
Set TypingSpeed 18ms
Set Theme { "name": "notedrop", "black": "#07130F", "red": "#FF6B6B", "green": "#57F2A0", "yellow": "#FFE082", "blue": "#64D2FF", "magenta": "#C792EA", "cyan": "#7CE8D0", "white": "#D7FFE8", "brightBlack": "#3F6B5A", "brightRed": "#FF8A8A", "brightGreen": "#89F7BD", "brightYellow": "#FFECB3", "brightBlue": "#9AE4FF", "brightMagenta": "#DEC0F5", "brightCyan": "#A8F5E3", "brightWhite": "#F2FFF8", "background": "#07130F", "foreground": "#D7FFE8", "selection": "#153A2D", "cursor": "#57F2A0" }

Hide
Type "rm -rf /tmp/nd-demo && mkdir -p /tmp/nd-demo/work && cd /tmp/nd-demo/work"
Enter
Type "export NOTEDROP_HOME=/tmp/nd-demo/home NOTEDROP_STATE_HOME=/tmp/nd-demo/state"
Enter
Type "printf '%s\n' '--- a/client.py' '+++ b/client.py' '@@ -12,1 +12,2 @@' '-delay = 2 ** attempt' '+delay = min(30, 2 ** attempt) + jitter()' > retry.diff"
Enter
Type "export PS1='\[\e[38;2;87;242;160m\]$\[\e[0m\] '"
Enter
Type "clear"
Enter
Sleep 300ms
Show

Sleep 400ms
Type "# 1. Start a shared mailbox between Codex and Claude (0 daemon, 0 MCP)"
Enter
Sleep 300ms
Type "export NOTEDROP_SESSION=$(notedrop new pr-42-retry 'Ship backoff retry limits')"
Enter
Sleep 900ms

Type "# 2. Codex hands off PR #42 with an attached diff"
Enter
Sleep 250ms
Type "id=$(notedrop --as codex send claude --kind handoff --subject 'PR #42 ready' --attach retry.diff 'Added exponential backoff + unit tests.')"
Enter
Sleep 800ms

Type "# 3. Claude reads unread summary, replies with a question, and acks"
Enter
Sleep 250ms
Type "notedrop --as claude inbox --summary"
Enter
Sleep 1.2s
Type `q=$(notedrop --as claude reply "$id" --kind question 'Cap backoff at 30s with jitter?')`
Enter
Sleep 700ms
Type `notedrop --as claude ack "$id"`
Enter
Sleep 500ms

Type "# 4. Codex closes out; human watches the whole thread live"
Enter
Sleep 250ms
Type `notedrop --as codex reply "$q" --kind closeout 'Capped at 30s + jitter in 8d41e9b. Merged.' >/dev/null`
Enter
Sleep 500ms
Type "notedrop tail --summary"
Enter
Sleep 2.4s

Type "clear"
Enter
Sleep 250ms
Type "# 5. Recover a multi-hour room in one command after compaction or vendor switch"
Enter
Sleep 250ms
Type "notedrop --as claude brief"
Enter
Sleep 3.4s

Hide
Type "rm -rf /tmp/nd-demo"
Enter
