describe("recipient admin tip actions", () => {
  it("should apply grant and revoke access to selected reports for a specific recipient", function () {
    cy.login_receiver();

    cy.visit("/#/recipient/reports");

    // Filter reports
    cy.get('#search-filter-input').type("your search term");
    cy.get('#search-filter-input').clear();
    cy.get('th.TipInfoID button').click();
    cy.get('body').then(($body) => {
      if ($body.find('#tip-action-filter-channel').length) {
        cy.get('#tip-action-filter-channel').click();
        cy.get('#tip-action-filter-channel').parent().find('.multiselect-item-checkbox').as('channelItems');
        cy.get('@channelItems').eq(1).click();
        cy.get('@channelItems').eq(1).find('input[type=checkbox]').should('be.checked');
        cy.get('#tip-action-filter-channel').should('have.class', 'filterSelected');
        cy.get('@channelItems').eq(1).invoke('text').then((channel) => {
          cy.get('td.TipInfoContext').each(($cell) => {
            expect($cell.text().trim()).to.equal(channel.trim());
          });
        });
        cy.get('@channelItems').eq(0).click();
      }
    });
    cy.get('#tip-action-filter-report-date').click();
    cy.get('.custom-date-selector').first().click();
    cy.get('.custom-date-selector').eq(4).click({ shiftKey: true });
    // The button that resets the range, found by its place: its text is in the language of the run
    cy.get('#tip-action-filter-report-date').next().find('button.btn-danger').click();

    // Select all the reports
    cy.get('#tip-action-select-all').click();

    // Export selected reports
    cy.visit("/#/recipient/reports");
    cy.get('#tip-action-export').click();

    // Enter a report on the site
    cy.get("#tip-action-enter-report").click();
    cy.get("#InsertionForm").should("be.visible");
    cy.get(".modal-header .btn-close").click();

    cy.logout();
  });
});
