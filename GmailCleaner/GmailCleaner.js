/*
Gmail Cleaner Script - Unified Version (Refactored)
==================================================

This script helps you automatically manage your Gmail by tagging and optionally deleting older emails based on labels. 
It's particularly useful for managing promotional emails, newsletters, and other content you only want to keep temporarily.

How It Works
-----------
The script has two main modes:
1. Tag Only Mode: Labels emails for future deletion without removing them
2. Auto Delete Mode: Removes emails that have been previously tagged for deletion

Basic Flow:
1. Create Gmail filters to auto-label incoming emails (e.g., "del/x30" for 30-day retention)
2. The script runs periodically to:
   - Tag Mode: Mark emails older than their retention period
   - Auto Delete Mode: Remove previously tagged emails that also have the auto-delete label
   - Send notification emails about actions taken

Setup Instructions
----------------
1. Go to script.google.com
2. Create a new project
3. Add three files to your project:
   - Copy this script (gmail-cleaner-refactored.js) into the editor
   - Add Utils.js with utility functions
   - Add Config.js with your email address: var Config = { emailAddress: 'your-email@gmail.com' };
4. Configure your settings in the config section below:
   - Set up your retention periods in 'filters'
   - Start with debug: true for testing

5. Initial Testing:
   A. Tag Only Mode Test:
      - Run 'GmailCleanerTagOnlyTest()' function
      - Check logs and email notifications
   
   B. Auto Delete Mode Test:
      - Run 'GmailCleanerAutoDeleteTest()' function
      - Verify correct emails are being processed

6. Production Setup:
   - Set debug: false
   - Set up triggers (clock icon in sidebar):
     * Create trigger for 'GmailCleanerTagOnly()' - run daily
     * Create trigger for 'GmailCleanerAutoDelete()' - run weekly

Label Format
-----------
Primary Labels:
- "del/x30" format (where 30 is days to keep)
- Examples:
  * del/x2  - Keep for 2 days  (FilterType.LABEL)
  * del/x7  - Keep for 7 days
  * del/x30 - Keep for 30 days
  * del/x90 - Keep for 90 days
- Auto cleanup
  * del/ax90 - Keep for 30 days but auto clear emails (FilterType.AUTO_CLEANUP)

System Labels:
- d/t       - Marks emails tagged for deletion
- del/auto  - Marks emails ready for auto-deletion (works in coordination with FilterType.LABEL)

Configuration Options
-------------------
debug: true/false         - Test mode vs actual deletions
sendEmails: true/false    - Enable email notifications
limit: number            - Max emails to process per run
cadence: string         - Grouping period (daily/weekly/monthly)
deleteBufferDays: number - Days to wait before deletion

Safety Features
-------------
- Debug mode for testing
- Auto delete skips conversations that are starred or that you replied to
- Email notifications
- Configurable retention periods
- Process limits
- Buffer period before deletion

Tips
----
- Start with debug mode ON
- Test with small email batches
- Monitor execution logs
- Check email notifications
- Use shorter periods for newsletters (7-30 days)
- Use longer periods for important emails (90+ days)

Troubleshooting
-------------
- Verify label names exactly match
- Check Gmail permissions
- Review execution logs
- Confirm trigger setup
- Verify label application

For more information: https://github.com/amalani/UsefulScripts/tree/master/GMailDeleteOlderThan
*/

// ===== CONFIGURATION =====


// Merge config with Config.js settings
function getFullConfig() {
    if (typeof Config === 'undefined') {
        throw new Error('Config.js file is missing. Please add Config.js with: var Config = { emailAddress: "your-email@gmail.com" };');
    }
    
    return Object.assign({}, config, Config);
}

// ===== UTILITY FUNCTIONS =====
// NOTE: Include these files in your Google Apps Script project:
// 1. Config.js - Contains sensitive configuration (emailAddress, etc.)
// 2. Utils.js - Contains utility functions:
//    - Date Extensions (addDays, getLastSunday, getWeekNumber, getShortMonthName)
//    - GMailLabelUtils (getLabel, getOrCreateLabel, getNestedLabels, isLabelEmpty, isTreeEmpty, deleteEmptyLabels)
//    - MailUtils (sendEmail, sendHtmlEmail)
//    - Configuration validation (validateConfig)
//    - Setup helper (setupGmailCleaner)
//    - Trigger creation (createTriggers)

// ===== MAIN CLASSES =====

// Base class with shared functionality
class GmailCleanerBase {
    constructor(config) {
        this.config = config;
        if (this.config.deleteBufferDays < 0) {
            throw new Error("DeleteBuffer needs to be positive: " + this.config.deleteBufferDays);
        }
    }

    // Shared Label Utilities
    getDeleteLabelPrefix(debug) {
        var deleteLabelPrefix = "d";
        GMailLabelUtils.getOrCreateLabel(deleteLabelPrefix);
        // Return the name, not the label object: calling getName() on Gmail objects
        // intermittently fails with "Could not locate target object".
        return deleteLabelPrefix;
    }

    getDeleteLabelByCadence(debug, cadence, dt) {
        var labelDeletePrefix = this.getDeleteLabelPrefix(debug);
        var suffix = "";
        var dtNow = dt;
        
        if (cadence == "weekly") {
            dtNow = dtNow.getLastSunday();
            suffix = "-w" + dtNow.getWeekNumber();
            return labelDeletePrefix + "/" + dtNow.getShortMonthName() + "-" + dtNow.getDate();
        } else if (cadence == "fortnight") {
            if (dtNow.getDate() <= 14) {
                dtNow.setDate(1);
            } else {
                dtNow.setDate(15);
            }
            suffix = "-bm";
        } else if (cadence == "yearly") {
            dtNow.setDate(1);
            return labelDeletePrefix + "/" + 
                   Utilities.formatDate(dtNow, Session.getScriptTimeZone(), "yyyy") + suffix;
        } else if (cadence == "monthly") {
            dtNow.setDate(1);
            return labelDeletePrefix + "/" + 
                   Utilities.formatDate(dtNow, Session.getScriptTimeZone(), "yyyy") + 
                   "." + (dt.getMonth() + 1) + "-" + dt.getShortMonthName() + suffix;
        } else if (cadence == "daily") {
            return labelDeletePrefix + "/" + dt.getShortMonthName() + "-" + dt.getDate();
        } else {
            throw Error("Cadence " + cadence + " not found.");
        }
        
        return labelDeletePrefix + "/" + 
               Utilities.formatDate(dtNow, Session.getScriptTimeZone(), "yyyy-MM-dd") + suffix;
    }

    // These return label names (strings). Use GMailLabelUtils.getOrCreateLabel(name)
    // when the label object itself is needed.
    getDeleteLabelName(debug, cadence, dtNow) {
        var dt = dtNow || new Date();
        return this.getDeleteLabelByCadence(debug, cadence, dt);
    }

    getDeleteLabelTagName(debug) {
        return this.getDeleteLabelPrefix(debug) + "/t";
    }

    threadHasLabel(thread, labelName) {
        return withRetry(function() {
            return thread.getLabels().some(function(label) {
                return label.getName() == labelName;
            });
        });
    }

    getDeletionDate(bufferDays) {
        return new Date().addDays(bufferDays);
    }

    // Shared utility for creating email field objects
    createEmailField(email, thread) {
        return {
            dt: email.getDate().toISOString().split("T")[0],
            from: email.getFrom(),
            subject: email.getSubject(),
            url: "https://mail.google.com/mail/u/0/#all/" + thread.getId(),
            starred: thread.hasStarredMessages(),
        };
    }

    // Shared HTML table generation
    generateSummaryTable(results) {
        var summary = [];
        var deletedCount = 0;

        summary.push('<table width="100%" border="1" style="border: 1px solid #ccc; border-collapse: collapse;"><tr><td style="padding: 2px; min-width: 30px; border: 1px solid #ccc;">Date</td><td style="padding: 2px; border: 1px solid #ccc;">Star</td><td style="padding: 2px; border: 1px solid #ccc;">From</td><td style="padding: 2px; border: 1px solid #ccc;">Subject</td></tr>');
        var columnCount = 4;

        for (var i = 0; i < results.length; i++) {
            var result = results[i];
            if (result.deletedCount != 0) {
                deletedCount += result.deletedCount;
                var filterSummary = [];
                filterSummary.push("<tr><td style=\"padding: 2px; border: 1px solid #ccc;\" colspan=\"" + columnCount + "\"><br/>" + result.message + "<br/><br/></td></tr>");
                result.messageFields.sort((a, b) => (a.from > b.from ? 1 : -1));

                for (var j = 0; j < result.messageFields.length; j++) {
                    var isStarred = "";
                    if (result.messageFields[j].starred) {
                        isStarred = "⭐";
                    }
                    filterSummary.push(
                        "<tr><td style=\"padding: 2px; border: 1px solid #ccc;\">" + result.messageFields[j].dt +
                        "</td><td style=\"padding: 2px; border: 1px solid #ccc;\">" + isStarred +
                        "</td><td style=\"padding: 2px; border: 1px solid #ccc;\">" + result.messageFields[j].from +
                        '</td><td style="padding: 2px; border: 1px solid #ccc;"><a href="' + result.messageFields[j].url + '" target="_blank">' +
                        result.messageFields[j].subject + "</a></td></tr>"
                    );
                }
                summary.push(...filterSummary);
            }
        }

        summary.push("</table><br/>&nbsp;<br/>");
        return { summary: summary, totalCount: deletedCount };
    }

    // Abstract method - must be implemented by subclasses
    processEmails(filterConfig) {
        throw new Error("processEmails() must be implemented by subclass");
    }

    // Abstract method - must be implemented by subclasses
    getNotificationMessage(deletedCount) {
        throw new Error("getNotificationMessage() must be implemented by subclass");
    }

    // Shared run method
    run() {
        var results = [];

        // Process each filter
        for (var filter = 0; filter < this.config.filters.length; filter++) {
            var result = this.processEmails(this.config.filters[filter]);
            results.push(result);
        }

        // Generate summary
        var summaryData = this.generateSummaryTable(results);
        var summary = summaryData.summary;
        var deletedCount = summaryData.totalCount;

        // Add notification message
        var notificationData = this.getNotificationMessage(deletedCount);
        summary.unshift(notificationData.message);

        // Send email if configured
        if (this.config.sendEmails && deletedCount > 0) {
            console.log(summary);
            var subject = "[Gmail-Cleaner] " + notificationData.subject;
            MailUtils.sendEmail(this.config.debug, subject, summary, this.config.emailAddress, "[Gmail-Cleaner]");
        }
    }
}

// Tag Only Class (labels emails for deletion)
class GmailTagger extends GmailCleanerBase {
    processEmails(filterConfig) {
        var label = filterConfig.label;
        var days = filterConfig.daysToKeep;
        var debug = this.config.debug;
        var limit = this.config.limit;
        var cadence = this.config.cadence;
        var deleteBufferDays = this.config.deleteBufferDays;
        
        var cutOff = new Date();
        cutOff.setDate(cutOff.getDate() - days);

        var dtString = Utilities.formatDate(cutOff, Session.getScriptTimeZone(), "yyyy-MM-dd");
        var deleteTagName = this.getDeleteLabelTagName(debug);
        var deleteTag = GMailLabelUtils.getOrCreateLabel(deleteTagName);
        var filter = "label:" + label + " before:" + dtString + " -label:" + deleteTagName;

        var deletionDate = this.getDeletionDate(deleteBufferDays);
        var dateLabelName = this.getDeleteLabelName(debug, cadence, deletionDate);
        var dayLabelName = dateLabelName + "/" + days;
        var deleteLabelDateOnly = GMailLabelUtils.getOrCreateLabel(dateLabelName);
        var deleteLabelWithDay = GMailLabelUtils.getOrCreateLabel(dayLabelName);

        var fields = [];
        var count = 0;
        
        try {
            var threads = GmailApp.search(filter, 0, limit);
            for (var thread = 0; thread < threads.length; thread++) {
                if (this.threadHasLabel(threads[thread], deleteTagName)) {
                    continue;
                }

                var messages = GmailApp.getMessagesForThread(threads[thread]);
                for (var message = 0; message < messages.length; message++) {
                    var email = messages[message];

                    if (email.getDate() < cutOff) {
                        // Add delete tag
                        threads[thread].addLabel(deleteTag);
                        // Add Date label for easy deletes
                        threads[thread].addLabel(deleteLabelDateOnly);
                        // Add delete category / day label (/7 or /30 etc)
                        threads[thread].addLabel(deleteLabelWithDay);

                        fields.push(this.createEmailField(email, threads[thread]));
                        count++;
                    }
                }
            }
        } catch (e) {
            console.log(e);
        }

        var msg = "<strong>" + days + " days: " + count + "</strong> received before " + cutOff.toDateString() +
                  " [<a href='https://mail.google.com/mail/u/0/#label/" + dayLabelName + "'>" +
                  dayLabelName + "</a>]";
        console.log(msg);
        return { message: msg, deletedCount: count, messageFields: fields };
    }

    getNotificationMessage(deletedCount) {
        var deletionDate = this.getDeletionDate(this.config.deleteBufferDays);
        let labelName = this.getDeleteLabelName(this.config.debug, this.config.cadence, deletionDate);

        var message = "Tagged " + deletedCount + " messages for deletion - assigned label [<a href='https://mail.google.com/mail/u/0/#label/" +
                     labelName + "'>" + labelName + "</a>].<br/>";
        var subject = "Emails tagged for deletion";

        if (!this.config.debug) {
            message = "Tagged total " + deletedCount + " messages.<br/><br/>";
            subject = "Emails tagged for deletion";
        }

        return { message: message, subject: subject };
    }
}

// Auto Delete Class (deletes tagged emails)
class GmailAutoDeleter extends GmailCleanerBase {
    // Your own addresses (account + send-as aliases), lower case
    getMyAddresses() {
        if (!this.myAddresses) {
            this.myAddresses = [Session.getEffectiveUser().getEmail()]
                .concat(GmailApp.getAliases())
                .map(address => address.toLowerCase());
        }
        return this.myAddresses;
    }

    isFromMe(message) {
        var from = message.getFrom();
        var match = from.match(/<([^<>]*)>\s*$/);
        var address = (match ? match[1] : from).trim().toLowerCase();
        return this.getMyAddresses().includes(address);
    }

    // Conversations with a starred message, or one you sent, are never deleted
    isProtected(thread, messages) {
        return thread.hasStarredMessages() || messages.some(message => this.isFromMe(message));
    }

    // Collects up to `limit` deletable threads. Pages past protected ones so they
    // don't use up the limit on every run.
    findDeletableThreads(filter, limit) {
        var found = [];
        var skipped = 0;

        for (var start = 0; found.length < limit; start += limit) {
            var threads = GmailApp.search(filter, start, limit);
            for (var i = 0; i < threads.length && found.length < limit; i++) {
                var messages = GmailApp.getMessagesForThread(threads[i]);
                if (this.isProtected(threads[i], messages)) {
                    skipped++;
                } else {
                    found.push({ thread: threads[i], messages: messages });
                }
            }
            if (threads.length < limit) {
                break;
            }
        }

        if (skipped > 0) {
            console.log("Kept " + skipped + " conversations that are starred or that you replied to");
        }
        return found;
    }

    processEmails(filterConfig) {
        var label = filterConfig.label;
        var days = filterConfig.daysToKeep;
        var debug = this.config.debug;
        var limit = this.config.limit;
        
        var deleteTagName = this.getDeleteLabelTagName(debug);

        var filter = "";
        if (filterConfig.filterType == FilterType.AUTO_CLEANUP) {
            // Auto filter mode - Use only the auto filter as the label.
            // Example: del/auto-x30 + del/t
            filter = "label:" + label + " label:" + deleteTagName;
        } else if (filterConfig.filterType == FilterType.LABEL) {
            // Label based auto filter - Use label name + auto filter label presence check
            // Example: del/x30 + del/t + del/auto
            filter = "label:" + label + " label:" + deleteTagName + " label:" + this.config.auto_delete_label;
        } else {
            throw new Error("Invalid filter type: " + filterConfig.filterType);
        }

        console.log("Auto-delete filter: " + filter);

        var fields = [];
        var count = 0;
        
        try {
            var deletable = this.findDeletableThreads(filter, limit);
            for (var thread = 0; thread < deletable.length; thread++) {
                var messages = deletable[thread].messages;
                for (var message = 0; message < messages.length; message++) {
                    var email = messages[message];

                    console.log("\t" + email.getDate().toISOString().split("T")[0] + " " + email.getFrom() + ": " + email.getSubject());

                    fields.push(this.createEmailField(email, deletable[thread].thread));
                    
                    if (!debug) {
                        email.moveToTrash();
                    }
                    count++;
                }
            }
        } catch (e) {
            console.log(e);
        }

        var cutOff = new Date();
        cutOff.setDate(cutOff.getDate() - days);

        console.log("\t" + label + ": " + days + " days: " + count + " emails deleted received before " + cutOff.toDateString());
        var msg = "<strong>" + days + " days: " + count + "</strong> emails deleted received before " + cutOff.toDateString() + " [<a href='https://mail.google.com/mail/u/0/#label/" + label + "'>" + label + "</a>].";
        return { message: msg, deletedCount: count, messageFields: fields };
    }

    getNotificationMessage(deletedCount) {
        var message = "Auto-deleted " + deletedCount + " messages.<br/>";
        var subject = "Emails auto deleted";
        
        if (!this.config.debug) {
            message = "Deleted total " + deletedCount + " messages.<br/><br/>";
            subject = "Emails deleted";
        }

        return { message: message, subject: subject };
    }
}

// ===== MAIN ENTRY POINTS =====

// Main function for tagging emails
function GmailCleanerTagOnly(deleteLabels = false) {
    var fullConfig = getFullConfig();
    var runner = new GmailTagger(fullConfig);
    runner.run();

    // Triggers pass an event object as the first argument, so require an explicit true.
    if (deleteLabels === true) {
        deleteEmptyLabelsWithConfig(fullConfig);
    }
}

// Main function for auto-deleting emails
function GmailCleanerAutoDelete(deleteLabels = false) {
    var fullConfig = getFullConfig();
    var runner = new GmailAutoDeleter(fullConfig);
    runner.run();

    // Triggers pass an event object as the first argument, so require an explicit true.
    if (deleteLabels === true) {
        deleteEmptyLabelsWithConfig(fullConfig);
    }
}

// Main function for auto-deleting emails
function GmailCleanerDeleteEmptyLabels(deleteLabels = true) {
    var fullConfig = getFullConfig();
      deleteEmptyLabelsWithConfig(fullConfig);
}

// Unified entry point
function GmailCleaner(mode = "tag") {
    if (mode === "delete") {
        GmailCleanerAutoDelete(false);
    } else {
        GmailCleanerTagOnly(false);
    }
}

// Test functions
function GmailCleanerTagOnlyTest() {
    var fullConfig = getFullConfig();
    var testConfig = {...fullConfig};
    testConfig.debug = true;
    testConfig.limit = 10; // Limit for testing
    
    var runner = new GmailTagger(testConfig);
    runner.run();
}

function GmailCleanerAutoDeleteTest() {
    var fullConfig = getFullConfig();
    var testConfig = {...fullConfig};
    testConfig.debug = true;
    testConfig.limit = 10; // Limit for testing
    
    var runner = new GmailAutoDeleter(testConfig);
    runner.run();
}

function GmailCleanerTest(mode = ScriptMode.TAG_ONLY) {
    if (mode === ScriptMode.AUTO_DELETE) {
        GmailCleanerAutoDeleteTest();
    } else {
        GmailCleanerTagOnlyTest();
    }
}

// ===== HELPER FUNCTIONS =====
// These functions use the utilities from Utils.js

// Helper function that uses GMailLabelUtils.deleteEmptyLabels
function deleteEmptyLabelsWithConfig(config) {
    GMailLabelUtils.deleteEmptyLabels(config);
}

// Setup helper that uses config parameter
function setup() {
    var fullConfig = getFullConfig();
    if (!validateConfig(fullConfig)) {
        throw new Error("Invalid configuration. Please check the logs and fix the issues.");
    }

    setupGmailCleaner(fullConfig);
}

// Quick test with limited emails
function quickTest() {
    var fullConfig = getFullConfig();
    var testConfig = {...fullConfig};
    testConfig.debug = true;
    testConfig.limit = 5;  // Process only 5 emails for testing
    
    console.log("=== Testing Tag Mode ===");
    var tagRunner = new GmailTagger(testConfig);
    tagRunner.run();
    
    console.log("=== Testing Auto-Delete Mode ===");
    var deleteRunner = new GmailAutoDeleter(testConfig);
    deleteRunner.run();
    
    console.log("Quick test completed - check logs for results");
}
