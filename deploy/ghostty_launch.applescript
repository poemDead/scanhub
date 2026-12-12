-- launchd 定时任务用：让开着的 Ghostty 新开一个窗口跑参数里的脚本，借 Ghostty 的权限。
-- AppleScript 开的窗口 wait after command:false 不生效，脚本跑完窗口会留着，所以这里等终端 pid 变 0 后按 id 关掉。
on run argv
	set cmd to item 1 of argv
	tell application "Ghostty"
		set w to new window with configuration {command:cmd, wait after command:false}
		set wid to id of w
	end tell
	repeat
		delay 10
		tell application "Ghostty"
			if not (exists window id wid) then return
			if (pid of focused terminal of selected tab of window id wid) is 0 then
				close window (window id wid)
				return
			end if
		end tell
	end repeat
end run
