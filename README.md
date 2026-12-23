# Photo sorter

You need Python from python.org. Tick "Add python.exe to PATH" when installing.

1. Optional, for camera dates: `py -m pip install pillow`
2. Double-click `start.bat`. It opens in your browser.
3. Paste a folder path and press Scan. This only shows the plan.
4. Press Apply to move the files. Undo last sort puts them back.

Photos go to `Sorted\year\year-month`. Exact duplicates go to `_Duplicates`, and nothing is deleted.
Space is freed only when you delete `_Duplicates` yourself. Edited or resized copies don't count as duplicates.
Try it on a copy of a small folder first. Skip OneDrive or Google Photos synced folders, because moves sync too.
