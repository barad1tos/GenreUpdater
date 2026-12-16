-- This script updates a property of a track in the Music app based on the provided track ID, property name, and property value.
-- It validates the inputs and handles errors gracefully, providing feedback on success or failure.
--
-- Usage:
-- update_property.applescript TrackPersistentID PropertyName PropertyValue
-- Example:
-- update_property.applescript 6342D31846D0E960 name "New Track Name"
-- Note: This script is designed to be run from the command line with arguments.
-- The script will return success or error messages based on the operation's outcome.

-- Native AppleScript text trimming (replaces shell script + python3 calls)
on trimText(theText)
	if theText is "" or theText is missing value then return ""
	set trimmed to theText as text
	-- Trim leading whitespace
	repeat while trimmed starts with " " or trimmed starts with tab or trimmed starts with return or trimmed starts with linefeed
		if length of trimmed ≤ 1 then return ""
		set trimmed to text 2 thru -1 of trimmed
	end repeat
	-- Trim trailing whitespace
	repeat while trimmed ends with " " or trimmed ends with tab or trimmed ends with return or trimmed ends with linefeed
		if length of trimmed ≤ 1 then return ""
		set trimmed to text 1 thru -2 of trimmed
	end repeat
	return trimmed
end trimText

-- Native AppleScript property name normalization (replaces shell script + python3 calls)
-- Converts to lowercase and replaces spaces/hyphens with underscores
on normalizePropertyName(propName)
	if propName is "" or propName is missing value then return ""
	-- First trim
	set trimmed to my trimText(propName)
	if trimmed is "" then return ""

	-- Convert to lowercase using ASCII codes and replace spaces/hyphens with underscores
	set lowered to ""
	repeat with c in characters of trimmed
		set charCode to id of c
		-- A-Z (65-90) -> a-z (97-122)
		if charCode ≥ 65 and charCode ≤ 90 then
			set lowered to lowered & (character id (charCode + 32))
		else if charCode is 32 or charCode is 45 or charCode is 9 then
			-- 32=space, 45=hyphen, 9=tab -> underscore
			set lowered to lowered & "_"
		else
			set lowered to lowered & c
		end if
	end repeat

	-- Collapse multiple underscores to single (handles "album  artist" -> "album_artist")
	repeat while lowered contains "__"
		set AppleScript's text item delimiters to "__"
		set parts to text items of lowered
		set AppleScript's text item delimiters to "_"
		set lowered to parts as text
		set AppleScript's text item delimiters to ""
	end repeat

	-- Trim leading/trailing underscores
	repeat while lowered starts with "_"
		if length of lowered ≤ 1 then return ""
		set lowered to text 2 thru -1 of lowered
	end repeat
	repeat while lowered ends with "_"
		if length of lowered ≤ 1 then return ""
		set lowered to text 1 thru -2 of lowered
	end repeat

	return lowered
end normalizePropertyName

on explainWriteError(trackRef, trackID, failure)
    tell application "Music"
        try
            if cloud status of trackRef is prerelease then
                return "Track " & trackID & " became prerelease (read-only): " & failure
            end if
        on error statusError
            return failure & ". Could not re-read cloud status for track " & trackID & ": " & statusError
        end try
    end tell
    return failure
end explainWriteError

on run argv
    set trackRef to missing value
    try
        -- Validate arguments
        if (count of argv) < 3 then
            return "Error: Not enough arguments. Usage: TrackID PropertyName PropertyValue"
        end if

        -- Parse arguments with validation
        set tID to item 1 of argv

        -- The track ID is Music.app's persistent ID (16 hex characters), which survives id renumbering
        if tID is missing value or tID is "" then
            return "Error: Missing track ID"
        end if

        set rawPropName to item 2 of argv
        set propDisplayName to my trimText(rawPropName)
        if propDisplayName is "" then
            return "Error: Missing property name"
        end if
        set normalizedPropName to my normalizePropertyName(propDisplayName)
        set supportedProps to {"name", "album", "artist", "album_artist", "genre", "year"}
        -- Verify it's one of the supported properties
        if normalizedPropName is not in supportedProps then
            return "Error: Unsupported property '" & propDisplayName & "'. Must be name, album, artist, album_artist, genre, or year."
        end if

        set propIdentifier to normalizedPropName
        set onlyEmptyYear to false
        if (count of argv) = 4 then
            if propIdentifier is not "year" or item 4 of argv is not "only-if-empty" then
                return "Error: Unsupported property update condition"
            end if
            set onlyEmptyYear to true
        end if

        set rawPropValue to item 3 of argv
        set propValue to my trimText(rawPropValue)
        if propValue is "" then
            return "Error: Empty property value"
        end if

        -- Get current year BEFORE tell block to avoid Music.app scope conflict
        -- (Music.app's 'year' property overrides Standard Additions' date 'year')
        set currentYear to year of (current date)
        set maxValidYear to currentYear + 2

        tell application "Music"
            -- First verify track exists to avoid wasting time
            try
                set trackExists to false
                set trackRef to (first track of library playlist 1 whose persistent ID is tID)
                set trackExists to true
            on error errMsg
                return "Error: Track " & tID & " not found: " & errMsg
            end try

            if trackExists then
                if cloud status of trackRef is prerelease then
                    return "Error: Track " & tID & " is prerelease (read-only)"
                end if

                -- Combined read-compare-write logic for each property
                set currentValue to ""

                if propIdentifier is "name" then
                    set currentValue to name of trackRef
                    if currentValue is not equal to propValue then
                        set name of trackRef to propValue
                    end if

                else if propIdentifier is "album" then
                    set currentValue to album of trackRef
                    if currentValue is not equal to propValue then
                        set album of trackRef to propValue
                    end if

                else if propIdentifier is "artist" then
                    set currentValue to artist of trackRef
                    if currentValue is not equal to propValue then
                        set artist of trackRef to propValue
                    end if

                else if propIdentifier is "album_artist" then
                    set currentValue to album artist of trackRef
                    if currentValue is not equal to propValue then
                        set album artist of trackRef to propValue
                    end if

                else if propIdentifier is "genre" then
                    set currentValue to genre of trackRef
                    if currentValue is not equal to propValue then
                        set genre of trackRef to propValue
                    end if

                else if propIdentifier is "year" then
                    set currentValue to (year of trackRef) as string
                    if onlyEmptyYear and currentValue is not "0" then
                        return "No Change: Track " & tID & " already has year " & currentValue
                    end if
                    if currentValue is not equal to propValue then
                        try
                            set propValueInt to propValue as integer
                            -- Soft validation: reject obviously invalid years
                            -- Allow future years (up to +2 years) for pre-releases and scheduled albums
                            if propValueInt < 1900 or propValueInt > maxValidYear then
                                return "Error: Year value '" & propValueInt & "' is out of reasonable range (1900-" & maxValidYear & ")"
                            end if
                            if onlyEmptyYear then
                                -- Resolve the empty-Year and prerelease guards as part of the write itself.
                                set year of (first track of library playlist 1 whose persistent ID is tID and year is 0 and cloud status is not prerelease) to propValueInt
                            else
                                set year of trackRef to propValueInt
                            end if
                        on error yearErr number errorNumber
                            if onlyEmptyYear and (errorNumber is -1728 or errorNumber is -1731) then
                                set observedYear to year of trackRef
                                if observedYear is not 0 then return "No Change: Track " & tID & " already has year " & observedYear
                            end if
                            return "Error: Failed to set year '" & propValue & "': " & my explainWriteError(trackRef, tID, yearErr)
                        end try
                    end if
                end if

                -- Return appropriate message
                if currentValue is equal to propValue then
                    return "No Change: Track " & tID & " " & propDisplayName & " already set to " & propValue
                end if
                return "Success: Updated track " & tID & " " & propDisplayName & " from '" & currentValue & "' to '" & propValue & "'"
            end if
        end tell
    on error errMsg
        if trackRef is not missing value then
            return "Error: " & my explainWriteError(trackRef, tID, errMsg)
        end if
        return "Error: " & errMsg
    end try
end run
