--[[
Library search in one tap: asks for a title, then opens KOReader's own OPDS browser
straight on the results, skipping the catalog list and the catalog's home page.

It adds the action "Library search" (Dispatcher: "kidshelf_search"), which a Zen UI
navbar tab, a gesture or a quick menu can run. The catalog is the one already set up
in KOReader's OPDS plugin, so its address and password live in one place.

Works with the stock OPDS browser and with Zen UI's version of it.
]]

local ConfirmBox = require("ui/widget/confirmbox")
local Dispatcher = require("dispatcher")
local InfoMessage = require("ui/widget/infomessage")
local InputDialog = require("ui/widget/inputdialog")
local NetworkMgr = require("ui/network/manager")
local UIManager = require("ui/uimanager")
local WidgetContainer = require("ui/widget/container/widgetcontainer")
local logger = require("logger")
local util = require("util")
local _ = require("gettext")

local WIFI_POLL_S, WIFI_WAIT_S = 0.5, 15 -- Wi-Fi takes a few seconds to come back after sleep

local Kidshelf = WidgetContainer:extend{
    name = "kidshelf",
}

function Kidshelf:init()
    Dispatcher:registerAction("kidshelf_search",
        { category = "none", event = "KidshelfSearch", title = _("Library search"), filemanager = true })
    self.ui.menu:registerToMainMenu(self)
    -- Zen UI pages can sit on top of the file browser; active widgets still get the event.
    if self.ui.active_widgets then
        table.insert(self.ui.active_widgets, self)
    end
end

function Kidshelf:addToMainMenu(menu_items)
    if self.ui.document then return end
    menu_items.kidshelf_search = {
        text = _("Library search"),
        sorting_hint = "search",
        callback = function() self:onKidshelfSearch() end,
    }
end

--- The kidshelf entry among the OPDS catalogs: kidshelf's usual port first, else the
--- first catalog the user added whose address looks like kidshelf's (http://host/opds).
function Kidshelf:findCatalog()
    local opds = self.ui.opds
    if not opds then return end
    opds:loadSettings()
    local stock = {}
    for _i, server in ipairs(opds.default_servers or {}) do
        stock[server.url] = true
    end
    local fallback
    for _i, server in ipairs(opds.servers or {}) do
        local url = server.url or ""
        if not stock[url] and url:match("^https?://[^/]+/opds/?$") then
            if url:match("^https?://[^/]+:8765/") then return server end
            fallback = fallback or server
        end
    end
    return fallback
end

function Kidshelf:onKidshelfSearch()
    local server = self:findCatalog()
    if not server then
        UIManager:show(InfoMessage:new{
            text = _("The library isn't set up yet. Ask a grown-up to add it to the OPDS catalogs."),
        })
        return true
    end
    local dialog
    dialog = InputDialog:new{
        title = _("Search the library"),
        input_hint = _("Book, series or author"),
        buttons = {{
            {
                text = _("Cancel"),
                id = "close",
                callback = function() UIManager:close(dialog) end,
            },
            {
                text = _("Search"),
                is_enter_default = true,
                callback = function()
                    local words = util.trim(dialog:getInputText() or "")
                    if words == "" then return end
                    UIManager:close(dialog)
                    self:whenConnected(function() self:search(server, words) end)
                end,
            },
        }},
    }
    UIManager:show(dialog)
    dialog:onShowKeyboard()
    return true
end

--- Wi-Fi off: KOReader asks to turn it on. On but still connecting (just woken up): wait.
function Kidshelf:whenConnected(callback)
    if NetworkMgr:isConnected() or not NetworkMgr:isWifiOn() then
        NetworkMgr:runWhenConnected(callback)
        return
    end
    local message = InfoMessage:new{ text = _("Connecting to Wi-Fi…"), dismissable = false }
    UIManager:show(message)
    local waited = 0
    local function poll()
        waited = waited + WIFI_POLL_S
        if NetworkMgr:isConnected() then
            UIManager:close(message)
            callback()
        elseif waited >= WIFI_WAIT_S then
            UIManager:close(message)
            UIManager:show(InfoMessage:new{ text = _("The Kindle can't find the Wi-Fi. Try again in a minute.") })
        else
            UIManager:scheduleIn(WIFI_POLL_S, poll)
        end
    end
    UIManager:scheduleIn(WIFI_POLL_S, poll)
end

--- Opens the OPDS browser without letting Zen UI load its default catalog first.
function Kidshelf:openBrowser(server)
    local OPDSBrowser = require("opdsbrowser")
    -- KOReader keeps track of one browser only: with two open, closing the second crashes the first.
    local open_already = self.ui.opds.opds_browser
    if open_already then open_already.close_callback() end
    OPDSBrowser._zen_default_navigated = true
    local ok, err = pcall(function() self.ui.opds:onShowOPDSCatalog() end)
    OPDSBrowser._zen_default_navigated = nil
    if not ok then error(err) end
    local browser = self.ui.opds.opds_browser
    browser._zen_default_navigated = true
    -- What tapping the catalog in the list would have set:
    browser.root_catalog_title = server.title
    browser.root_catalog_username = server.username
    browser.root_catalog_password = server.password
    browser.root_catalog_raw_names = server.raw_names
    -- Back from the results goes to the library's home page, and from there out of the
    -- browser instead of to the list of catalogs.
    browser.paths = { { url = server.url, title = server.title } }
    browser.onReturn = function(b)
        if #b.paths <= 1 then
            b.close_callback()
            return true
        end
        return OPDSBrowser.onReturn(b)
    end
    return browser
end

function Kidshelf:search(server, words)
    local message = InfoMessage:new{ text = _("Searching the library…"), dismissable = false }
    UIManager:show(message)
    UIManager:forceRePaint() -- the request below blocks the screen until it's answered

    -- Hold back the browser's technical error popups: on failure we ask a simpler question.
    local notices, show = {}, UIManager.show
    local browser
    local ok, err = pcall(function()
        browser = self:openBrowser(server)
        UIManager.show = function(_um, ...)
            table.insert(notices, { ... })
        end
        browser.catalog_title = _("Search") .. ": " .. words
        browser:updateCatalog(server.url:gsub("/+$", "") .. "/search?q=" .. util.urlEncode(words))
    end)
    UIManager.show = show
    UIManager:close(message)

    if ok and #browser.paths > 1 then
        for _i, args in ipairs(notices) do UIManager:show(unpack(args)) end
        return
    end
    logger.warn("kidshelf: search failed", err or (notices[1] and notices[1][1] and notices[1][1].text))
    if browser then browser.close_callback() end
    UIManager:show(ConfirmBox:new{
        text = _("The library didn't answer. Try again?"),
        ok_text = _("Try again"),
        ok_callback = function()
            self:whenConnected(function() self:search(server, words) end)
        end,
    })
end

return Kidshelf
