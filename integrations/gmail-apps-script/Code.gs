/**
 * Zero-cost Gmail -> Bottleneck bridge.
 *
 * Run setupBottleneckGmailBridge() once from Google Apps Script while signed
 * into the mailbox that receives supplier alerts. The cloud trigger then polls
 * unread messages carrying the Gmail label "Bottleneck/Incoming" and sends
 * their verified content to the deployed Cloud Run ingestion endpoint.
 */

// Configure in Apps Script: Project Settings -> Script Properties
//   BOTTLENECK_API   full URL of /integrations/email/ingest
//   BOTTLENECK_TOKEN the ingest service token (same value as BOTTLENECK_INGEST_TOKEN)
const DEFAULT_BOTTLENECK_API =
  "https://bottleneck-545600829568.asia-south2.run.app/integrations/email/ingest";

function bottleneckConfig_() {
  const properties = PropertiesService.getScriptProperties();
  const token = properties.getProperty("BOTTLENECK_TOKEN");
  if (!token) {
    throw new Error("Set the BOTTLENECK_TOKEN script property to the Bottleneck ingest service token.");
  }
  return { url: properties.getProperty("BOTTLENECK_API") || DEFAULT_BOTTLENECK_API, token: token };
}
const INCOMING_LABEL = "Bottleneck/Incoming";
const PROCESSED_LABEL = "Bottleneck/Processed";

function setupBottleneckGmailBridge() {
  getOrCreateLabel_(INCOMING_LABEL);
  getOrCreateLabel_(PROCESSED_LABEL);

  ScriptApp.getProjectTriggers()
    .filter((trigger) => trigger.getHandlerFunction() === "syncSupplierFailureEmails")
    .forEach((trigger) => ScriptApp.deleteTrigger(trigger));

  ScriptApp.newTrigger("syncSupplierFailureEmails")
    .timeBased()
    .everyMinutes(1)
    .create();

  return "Bottleneck Gmail bridge installed. Label a supplier email Bottleneck/Incoming.";
}

function syncSupplierFailureEmails() {
  const incoming = getOrCreateLabel_(INCOMING_LABEL);
  const processed = getOrCreateLabel_(PROCESSED_LABEL);
  const config = bottleneckConfig_();
  const threads = GmailApp.search(`label:"${INCOMING_LABEL}" -label:"${PROCESSED_LABEL}"`, 0, 20);

  threads.forEach((thread) => {
    thread.getMessages().forEach((message) => {
      const payload = {
        message_id: message.getId(),
        sender: message.getFrom(),
        subject: message.getSubject(),
        body: message.getPlainBody().slice(0, 20000),
        received_at: message.getDate().toISOString(),
      };
      const response = UrlFetchApp.fetch(config.url, {
        method: "post",
        contentType: "application/json",
        headers: { Authorization: "Bearer " + config.token },
        payload: JSON.stringify(payload),
        muteHttpExceptions: true,
      });
      if (response.getResponseCode() < 200 || response.getResponseCode() >= 300) {
        throw new Error(`Bottleneck rejected Gmail message ${message.getId()}: ${response.getContentText()}`);
      }
    });
    thread.addLabel(processed);
    thread.removeLabel(incoming);
  });
}

function getOrCreateLabel_(name) {
  return GmailApp.getUserLabelByName(name) || GmailApp.createLabel(name);
}
