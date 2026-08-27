0.1.0
- initial commit of README, main.py, requirements.txt
- initial commit of .gitignore, event_map.xlsx, programs.xlsx, time_slots.xlsx

0.1.1
- software now schedules classes with similar equipment at similar times to ensure the equipment is not double booked

0.1.2
- fixed issues with scheduler not being able to schedule multiple classes

0.1.3
- cleaned up file system
- added code to access new folder instead of hardcoded paths
- updated README and .gitignore

0.1.4
- moved data loading and solver functionalities to their own functions
- switched from hardcoded file paths to project-root relative pathing using pathlib
- removed hardcoded file paths

0.2.0
- Renamed main.py to scheduler.py (FastAPI requires its entry point to be named main.py).
- Added apps_script/ folder to organize test Apps Script code for potential future use.
- Added apps_script/sheets_toJson_toDrive.ts as a test script to validate JSON data generated from Google Sheets.
- Set up FastAPI to validate data transfer between Apps Script and FastAPI via ngrok before integrating with scheduler code.

0.3.0
scheduler.py
- removed use of .xlsx file dependencies, relevant data will be part of the API payload
- using chained equality to ensure first equipment slot starts exactly at warmup end
- scheduler returns JSON dict instead of printing to console
- output grouped in blocks of 5-min increments (best for apps script parsing) 
main.py
- added FastAPI endpoint POST /schedule
- SheduleRequest model accepts payload parameters
- calls run_scheduler() (in scheduler.py) and returns the result as JSON response

0.3.1
- added logging to scheduler.py.  Logs will be saved to log folder in project root
- updated .gitignore to exclude log files

0.3.2
- added dockerfile for google cloud deployment

0.3.3
- modified logger to print to terminal allowing Google Cloud Logging to capture terminal printouts
- created deploy.sh bash to re-upload and re-deploy docker image to cloud if changes to codebase

0.4.0
- increase scheduler flexibility so equipment slots are not fixed, no overlap, contiguous

0.4.1
- added "program" parameter to class equipment for clearer identification in printed schedule
- increased the input coverage to include an extra coach: read coach K, print column K
- added function to print schedule as is if returned as infeasible and highlight conflicting equipment blocks

0.5.0
- restructured run_scheduler() into an iterative removal loop which attempts a full solve, 
identifies and removes most conflicting class and retries until schedule is solved. 
- added add_flagged_classes() to append removed classes to solved result as flagged class
- added build_unresolved_schedule() as a fallback if schedule cannot be resolved 
Apps Script
- implemented a color system per equipment and error cells for quick and intuitive visual identification.

0.5.1
- changed add_flagged_classes() from whole-class to per-equipment-block flagging for easy visual identification within the printed schedule
- updated README

0.6.0
- remove Pydantic model from main.py to reflect more complex 2 dict structure, add ping function
- added constraint and helper method to prevent multiple classes sharing the same MINI and FR rooms
- added constraint and helper method to group equipment blocks within the same room for young child classes 
- added constraint and helper method to add break blocks midway through competitive classes

0.6.1
- fixed scheduling bug when assigning breaks to competitive classes

0.6.2
- added constraint to prioritize specific equipment for competitive classes

0.6.3
- refractored scheduling pipeline into smaller helper methods
- updated project versioning scheme to better reflect architectural milestones

0.6.4 
- Added debug statements to investigate and resolve a room constraint bug affecting FR room equipment
- Added validation to ensure room constraints are applied only to "mini-room" types

0.7.0
- Added functionality to add conditioning blocks to comp classes

0.7.1
- fixed bug forcing comp class priority for specific equipment when it could be rescheduled to accommodate rec classes
- divide error messages to clarify exact issues with scheduling instead of a general error

0.7.2
- update error messages for clearer issue-specific messages
- added a room constraint for equipment in FR room which had been removed in 0.6.4

0.8.0
- modified iterative removal loop into a 2-pass validation to prevent unnecessary class removals. Flag room conflicts instead.

0.9.0
- Implemented equipment listing to allow classes to use alternative equipment in other rooms when regular equipment conflicts.
