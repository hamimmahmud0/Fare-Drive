Fare drive is a cli based drive hosting pipeline that can be used to host storage in this device with tunneling with cloudfare. Drive works similar to mega.


Fare drive will have two modes:
 1. client
 2. server

Features:
 - auto sync
 - set storage limit
 - put method to put any file or directory
 - get method to get any file or directory
 - share method to generate share link
 - delete method to delete any file or directory
 - a config file to store necessary config
 - login with username and password
 - login with token
 - can handle transfer of large files (up to 10GB)
 - access token generation with expiration time. Access token encodes tunnel url also which is decoded by client to auto connect endpoint. Access token doesn't require username and password.
 - tunneling via cloudfared
 - trash bin
 - cloudfare accesstoken is at .env file. if use free tier account
 - `faretop` a `htop` like terminal monitoring interface for drive
   - up speed and down speed visibilty
   - storage usage visibilty
   - drive status visibilty
   - connected client visibility
   - uptime
   - cloudfare endpoint info

Build the pipeline