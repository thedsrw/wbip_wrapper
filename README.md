# Wallabag Instapaper Wrapper

**Read your Instapaper articles in KOReader**

This container serves a Python Flask app that emulates just enough of the [Wallabag API](https://app.wallabag.it/api/doc) and proxies 
it in to [Instapaper](https://www.instapaper.com/) for use with the [KOReader](http://koreader.rocks) [Wallabag plugin](https://github.com/koreader/koreader/wiki/Wallabag).

## Usage
0. Have a running docker setup.
1. Clone the repo
  ```
  $ git clone git@github.com:thedsrw/wbip_wrapper.git
  ```
2. Make a data directory:
  ```
  $ cd wbip_wrapper
  $ mkdir data
  ```
3. Store your [Instapaper API credentials](https://www.instapaper.com/main/request_oauth_consumer_token) in `code/my_secrets.py` like this:
  ```python
  oauth_creds = {
      "key": "0123456789abcdef0123456789abcdef",
      "secret": "0123456789abcdef0123456789abcdef"
  }
  ```
4. Launch your container!
  ```
  $ docker-compose up
  ```
5. Configure the [KOReader plugin](https://github.com/koreader/koreader/wiki/Wallabag)
   * You should front this container with a webserver running SSL. I use Apache, lets encrypt and mod_proxy, but anything works here. Use this URL in the configuration in KOReader.
   * Generally follow the [KOReader instructions](https://github.com/koreader/koreader/wiki/Wallabag)
   * Because the Client ID and Secret are stored in the container, you skip these in the KOReader plugin - they are ignored. My devices just have 'X' here.

6. **OR** reach out to _dlg_ on the [MobileRead Forums](https://www.mobileread.com), you can try their server and see if it works for you.


## Who can use your server
By default, anyone with an Instapaper account who can reach your server can log in. To limit it, list the allowed usernames in a `.env` file next to `docker-compose.yml`:
```
WBIP_ALLOWED_USERS=me@example.com,friend@example.com
```
This covers Instapaper logins and new KOReader sync accounts, so use the same username for both.

WBIP only fetches articles and images from public internet addresses. Bookmarks that point at your local network won't be downloaded.

## KOReader Sync
This is also a KOReader sync server. Use the same URL as the Wallabag plugin.

To sync KOReader progress to Instapaper, use the same username for the Instapaper account and the KOReader sync account, and enable **Send document metadata** in KOReader's progress sync settings. WBIP matches the Wallabag article ID in the downloaded filename to the Instapaper bookmark. After deploying this feature, log out and back in to Instapaper through the Wallabag plugin once so WBIP can associate its OAuth token with the username. Progress is sent to Instapaper the next time KOReader refreshes the entry list. Syncing Instapaper progress back into KOReader is not currently supported.

## Thank You
The code that builds the ePubs was taken from [Jacob Budin's Portable Wisdom](https://github.com/jacobbudin/portable-wisdom)

The sync service code is based on [Ryan El Kochta's version of koreader-sync](https://github.com/relkochta/koreader-sync).


Thank you.
