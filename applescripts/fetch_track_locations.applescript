-- Read the local file locations in bulk and identify each record by Music.app's persistent ID.
on run
	set fieldSeparator to ASCII character 30
	set recordSeparator to ASCII character 29
	script projection
		property trackIDs : {}
		property fileLocations : {}
		property rows : {}
	end script

	tell application "Music"
		set fileTracks to a reference to (every file track of library playlist 1)
		try
			set {projection's trackIDs, projection's fileLocations} to {persistent ID, location} of fileTracks
		on error errMsg number errNum
			if errNum is not -1728 then error errMsg number errNum
			if (count of (every file track of library playlist 1)) is not 0 then error errMsg number errNum
			return ""
		end try
		-- Reject a track reorder even if the two property columns still have the same length.
		if projection's trackIDs is not (persistent ID of fileTracks) then return "ERROR:FILE_TRACKS_CHANGED_DURING_READ"
	end tell

	set trackCount to count of projection's trackIDs
	if trackCount is not (count of projection's fileLocations) then return "ERROR:FILE_TRACKS_CHANGED_DURING_READ"

	repeat with trackIndex from 1 to trackCount
		set fileLocation to item trackIndex of projection's fileLocations
		if fileLocation is not missing value then
			try
				set filePath to POSIX path of fileLocation
			on error number -43
				-- The file is unavailable, for example when its volume is disconnected.
				set filePath to ""
			end try
			if filePath is not "" then
				-- Escape percent first so the projection can carry both delimiters losslessly.
				if filePath contains "%" then set filePath to my replaceText(filePath, "%", "%25")
				if filePath contains recordSeparator then set filePath to my replaceText(filePath, recordSeparator, "%1D")
				if filePath contains fieldSeparator then set filePath to my replaceText(filePath, fieldSeparator, "%1E")
				set end of projection's rows to (item trackIndex of projection's trackIDs) & fieldSeparator & filePath
			end if
		end if
	end repeat

	set oldDelimiters to AppleScript's text item delimiters
	set AppleScript's text item delimiters to recordSeparator
	set output to projection's rows as text
	set AppleScript's text item delimiters to oldDelimiters
	return output
end run

on replaceText(sourceText, searchText, replacementText)
	set previousDelimiters to AppleScript's text item delimiters
	set AppleScript's text item delimiters to searchText
	set segments to text items of sourceText
	set AppleScript's text item delimiters to replacementText
	set replacedText to segments as text
	set AppleScript's text item delimiters to previousDelimiters
	return replacedText
end replaceText
