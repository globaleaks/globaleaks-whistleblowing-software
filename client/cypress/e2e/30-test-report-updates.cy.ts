describe("updates of the reports", () => {
  const notice = "#MessagesConsoleBox .alert-warning";

  beforeEach(() => {
    cy.on("window:before:load", (win: any) => {
      win.WebSocket = class {
        constructor() {
          win.socket = this;
        }

        send() { /* the stub sends nothing */ }
      };
    });
  });

  const push = (id: string) =>
    cy.window().its("socket").then((socket: any) =>
      socket.onmessage({data: JSON.stringify({type: "report_update", id: id})}));

  it("should signal an update on the list of the reports", () => {
    cy.login_receiver();
    cy.visit("/#/recipient/reports");
    cy.get("#link-reload").should("have.class", "btn-outline-secondary");

    push("report");
    cy.get(notice).should("contain", "Refresh the page to see the new contents.");
    cy.get("#link-reload").should("have.class", "btn-warning").click();
    cy.get(notice).should("not.exist");
    cy.get("#link-reload").should("have.class", "btn-outline-secondary");
  });

  it("should notify the update of the report that is open", () => {
    cy.login_receiver();
    cy.visit("/#/recipient/reports");
    cy.get("#tip-0").first().click();
    cy.get("#tip-action-access-audit-log").should("be.visible");
    cy.get("#link-reload").should("have.class", "btn-outline-secondary");

    push("other-report");
    cy.get(notice).should("not.exist");

    cy.url().then(url => push(url.split("/").pop() as string));
    cy.get(notice).should("contain", "Refresh the page to see the new contents.");
    cy.get("#link-reload").should("have.class", "btn-warning");
    cy.get(notice + " .close-btn").click();
    cy.get(notice).should("not.exist");

    cy.url().then(url => push(url.split("/").pop() as string));
    cy.get(notice).should("be.visible");
    cy.get("#link-reload").should("have.class", "btn-warning").click();
    cy.get(notice).should("not.exist");
    cy.get("#link-reload").should("have.class", "btn-outline-secondary");
    cy.contains("The report has been updated since your last visit.").should("not.exist");
  });
});
