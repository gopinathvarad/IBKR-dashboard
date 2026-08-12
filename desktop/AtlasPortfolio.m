#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

@interface AppDelegate : NSObject <NSApplicationDelegate, WKNavigationDelegate>
@property(nonatomic, strong) NSWindow *window;
@property(nonatomic, strong) WKWebView *webView;
@property(nonatomic, strong) NSTask *backend;
@end

@implementation AppDelegate

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    [self createWindow];
    [self startBackend];
    [self waitForBackend:0];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return YES;
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    if (self.backend.running) {
        [self.backend terminate];
    }
}

- (void)createWindow {
    WKWebViewConfiguration *configuration = [[WKWebViewConfiguration alloc] init];
    self.webView = [[WKWebView alloc] initWithFrame:NSZeroRect configuration:configuration];
    self.webView.navigationDelegate = self;

    self.window = [[NSWindow alloc]
        initWithContentRect:NSMakeRect(0, 0, 1360, 860)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                  NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable |
                  NSWindowStyleMaskFullSizeContentView
        backing:NSBackingStoreBuffered
        defer:NO];
    self.window.title = @"Atlas Portfolio";
    self.window.titlebarAppearsTransparent = YES;
    self.window.backgroundColor = [NSColor colorWithRed:0.008 green:0.018 blue:0.047 alpha:1];
    self.window.contentView = self.webView;
    [self.window center];
    [self.window setFrameAutosaveName:@"AtlasPortfolioWindow"];
    [self.window makeKeyAndOrderFront:nil];

    NSString *loading = @"<!doctype html><meta charset='utf-8'><style>"
        "body{margin:0;background:#020617;color:#cbd5e1;font:15px -apple-system;display:grid;place-items:center;height:100vh}"
        ".card{text-align:center}.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#38bdf8;box-shadow:0 0 18px #38bdf8;margin-right:10px}"
        "</style><div class='card'><h2><span class='dot'></span>Starting Atlas Portfolio</h2>"
        "<p>Preparing the read-only IBKR dashboard…</p></div>";
    [self.webView loadHTMLString:loading baseURL:nil];
}

- (void)startBackend {
    NSURL *resources = NSBundle.mainBundle.resourceURL;
    NSURL *backendDirectory = [resources URLByAppendingPathComponent:@"backend" isDirectory:YES];
    NSURL *vendorDirectory = [resources URLByAppendingPathComponent:@"vendor" isDirectory:YES];
    NSURL *pythonHome = [resources URLByAppendingPathComponent:@"python" isDirectory:YES];
    NSURL *python = [pythonHome URLByAppendingPathComponent:@"bin/python3.11"];
    if (![NSFileManager.defaultManager isExecutableFileAtPath:python.path]) {
        [self showStartupError:@"The bundled Python runtime is missing. Rebuild Atlas Portfolio."];
        return;
    }

    NSURL *support = [[NSFileManager.defaultManager URLsForDirectory:NSApplicationSupportDirectory
                                                           inDomains:NSUserDomainMask].firstObject
        URLByAppendingPathComponent:@"AtlasPortfolio" isDirectory:YES];
    [NSFileManager.defaultManager createDirectoryAtURL:support
                            withIntermediateDirectories:YES
                                             attributes:nil
                                                  error:nil];
    NSURL *logURL = [support URLByAppendingPathComponent:@"server.log"];
    [NSFileManager.defaultManager createFileAtPath:logURL.path contents:nil attributes:nil];
    NSFileHandle *logHandle = [NSFileHandle fileHandleForWritingAtPath:logURL.path];

    NSMutableDictionary<NSString *, NSString *> *environment = [NSProcessInfo.processInfo.environment mutableCopy];
    environment[@"PYTHONPATH"] = vendorDirectory.path;
    environment[@"PYTHONHOME"] = pythonHome.path;
    environment[@"PYTHONDONTWRITEBYTECODE"] = @"1";
    environment[@"IBKR_HOST"] = @"127.0.0.1";
    environment[@"IBKR_PORT"] = environment[@"IBKR_PORT"] ?: @"7496";
    environment[@"IBKR_CACHE_DB"] = [support URLByAppendingPathComponent:@"portfolio.sqlite3"].path;

    self.backend = [[NSTask alloc] init];
    self.backend.executableURL = python;
    self.backend.currentDirectoryURL = backendDirectory;
    self.backend.arguments = @[@"-m", @"uvicorn", @"app:app", @"--host", @"127.0.0.1",
                               @"--port", @"8765", @"--loop", @"asyncio"];
    self.backend.environment = environment;
    self.backend.standardOutput = logHandle;
    self.backend.standardError = logHandle;

    NSError *error = nil;
    if (![self.backend launchAndReturnError:&error]) {
        [self showStartupError:[NSString stringWithFormat:@"The local dashboard service could not start: %@",
                                                            error.localizedDescription]];
    }
}

- (void)waitForBackend:(NSInteger)attempt {
    if (attempt >= 60) {
        [self showStartupError:@"The dashboard service did not become ready. See ~/Library/Application Support/AtlasPortfolio/server.log"];
        return;
    }
    NSURL *healthURL = [NSURL URLWithString:@"http://127.0.0.1:8765/api/health"];
    NSURLSessionDataTask *task = [NSURLSession.sharedSession
        dataTaskWithURL:healthURL
      completionHandler:^(NSData *data, NSURLResponse *response, NSError *error) {
        dispatch_async(dispatch_get_main_queue(), ^{
            NSHTTPURLResponse *http = (NSHTTPURLResponse *)response;
            if ([http isKindOfClass:NSHTTPURLResponse.class] && http.statusCode == 200) {
                [self.webView loadRequest:[NSURLRequest requestWithURL:[NSURL URLWithString:@"http://127.0.0.1:8765"]]];
            } else {
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.5 * NSEC_PER_SEC)),
                               dispatch_get_main_queue(), ^{ [self waitForBackend:attempt + 1]; });
            }
        });
    }];
    [task resume];
}

- (void)showStartupError:(NSString *)message {
    NSString *escaped = [message stringByReplacingOccurrencesOfString:@"&" withString:@"&amp;"];
    escaped = [escaped stringByReplacingOccurrencesOfString:@"<" withString:@"&lt;"];
    escaped = [escaped stringByReplacingOccurrencesOfString:@">" withString:@"&gt;"];
    NSString *html = [NSString stringWithFormat:
        @"<body style='background:#020617;color:#fecaca;font:15px -apple-system;padding:40px'>"
         "<h2>Atlas Portfolio could not start</h2><p>%@</p></body>", escaped];
    [self.webView loadHTMLString:html baseURL:nil];
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSApplication *application = NSApplication.sharedApplication;
        AppDelegate *delegate = [[AppDelegate alloc] init];
        application.delegate = delegate;
        [application setActivationPolicy:NSApplicationActivationPolicyRegular];
        [application activateIgnoringOtherApps:YES];
        [application run];
    }
    return 0;
}
