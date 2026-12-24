page 50015 "IM Purchase Price API"
{
    // A buffer, so one page serves both the price lists and the older purchase prices.
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Purchase Price';
    EntitySetCaption = 'Purchase Prices';
    EntityName = 'purchasePrice';
    EntitySetName = 'purchasePrices';
    ODataKeyFields = "Line No.";
    SourceTable = "Price List Line";
    SourceTableTemporary = true;
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    Extensible = false;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(lineNumber; Rec."Line No.")
                {
                    Caption = 'Line Number';
                }
                field(itemNumber; Rec."Asset No.")
                {
                    Caption = 'Item Number';
                }
                field(vendorNumber; Rec."Source No.")
                {
                    Caption = 'Vendor Number';
                }
                field(variantCode; Rec."Variant Code")
                {
                    Caption = 'Variant Code';
                }
                field(unitOfMeasureCode; Rec."Unit of Measure Code")
                {
                    Caption = 'Unit of Measure Code';
                }
                field(currencyCode; Rec."Currency Code")
                {
                    Caption = 'Currency Code';
                }
                field(minimumQuantity; Rec."Minimum Quantity")
                {
                    Caption = 'Minimum Quantity';
                }
                field(directUnitCost; Rec."Direct Unit Cost")
                {
                    Caption = 'Direct Unit Cost';
                }
                field(startingDate; Rec."Starting Date")
                {
                    Caption = 'Starting Date';
                }
                field(endingDate; Rec."Ending Date")
                {
                    Caption = 'Ending Date';
                }
            }
        }
    }

    trigger OnOpenPage()
    var
        PriceCalculationMgt: Codeunit "Price Calculation Mgt.";
    begin
        if PriceCalculationMgt.IsExtendedPriceCalculationEnabled() then
            LoadPriceListLines()
        else
            LoadPurchasePrices();
    end;

    local procedure LoadPriceListLines()
    var
        PriceListLine: Record "Price List Line";
        LineNo: Integer;
    begin
        PriceListLine.SetRange(Status, PriceListLine.Status::Active);
        PriceListLine.SetRange("Price Type", PriceListLine."Price Type"::Purchase);
        PriceListLine.SetRange("Source Type", PriceListLine."Source Type"::Vendor);
        PriceListLine.SetRange("Asset Type", PriceListLine."Asset Type"::Item);
        PriceListLine.SetFilter("Amount Type", '%1|%2', PriceListLine."Amount Type"::Any, PriceListLine."Amount Type"::Price);
        if PriceListLine.FindSet() then
            repeat
                LineNo += 1;
                Rec := PriceListLine;
                Rec."Price List Code" := '';
                Rec."Line No." := LineNo;
                Rec.Insert();
            until PriceListLine.Next() = 0;
    end;

    local procedure LoadPurchasePrices()
    var
        PurchasePrice: Record "Purchase Price";
        LineNo: Integer;
    begin
        if PurchasePrice.FindSet() then
            repeat
                LineNo += 1;
                Rec.Init();
                Rec."Price List Code" := '';
                Rec."Line No." := LineNo;
                Rec."Asset No." := PurchasePrice."Item No.";
                Rec."Source No." := PurchasePrice."Vendor No.";
                Rec."Variant Code" := PurchasePrice."Variant Code";
                Rec."Unit of Measure Code" := PurchasePrice."Unit of Measure Code";
                Rec."Currency Code" := PurchasePrice."Currency Code";
                Rec."Minimum Quantity" := PurchasePrice."Minimum Quantity";
                Rec."Direct Unit Cost" := PurchasePrice."Direct Unit Cost";
                Rec."Starting Date" := PurchasePrice."Starting Date";
                Rec."Ending Date" := PurchasePrice."Ending Date";
                Rec.Insert();
            until PurchasePrice.Next() = 0;
    end;
}
